"""Главные обработчики: on_error, on_any_update, on_message."""
from __future__ import annotations

import logging
import hashlib
import time
import traceback

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from app.bot.admin_access import user_exempt_from_wiki_reply_spam_limits
from app.bot.clarify import (
    _maybe_handle_clarification_followup,
    _maybe_handle_clarify_correction_followup,
    _reply_is_expected_by_bot,
    _reply_no_guide_for_model,
    _try_send_error_code_clarify,
    _try_send_printer_clarify,
)
from app.bot.context_ai import (
    classify_message_as_question,
    generate_contextual_answer,
    judge_wiki_relevance,
)
from app.bot.decision_log import log_seen_message, log_skip
from app.bot.design_replies import _maybe_reply_printer_design_vs_question
from app.bot.error_codes_wiki import _error_code_candidates, _pick_error_code_doc
from app.bot.error_display import _format_error_code_info_ru
from app.bot.i18n import _detect_user_lang, _t, format_wiki_card
from app.bot.missed_questions import add_missed_question
from app.bot.ops_notify import notify_ops
from app.bot.reply_access import can_bot_reply_in_context, chat_topic_in_allowed_lists, should_process_incoming_wiki_message
from app.bot.reply_logging import add_to_recent_replies, log_bot_reply_for_message
from app.bot.review_mention import record_sent_bot_message, reply_for_user
from app.bot.stores import _record_bot_answer_context
from app.bot.telegram_log_mirror import LOG_MIRROR_TEXT_MAX
from app.bot.text_format import markdown_to_telegram_html
from app.bot.text_heuristics import (
    _extract_error_code,
    _is_conversational_chatter,
    _is_error_code_query,
    _is_generic_help_without_context,
    _is_marketplace_promo_message,
    _model_slug_hints,
    _topic_is_marketplace_commerce_intent,
)
from app.bot.user_context import (
    enrich_query as _enrich_ctx_query,
    record_bot_answer as _record_bot_ans,
    record_user_message as _record_user_msg,
)
from app.bot.wiki_ranking import _response_wiki_url_acceptable, _search_best_with_model_bias
from app.error_codes_catalog import ErrorCodeInfo
from app.ru_layer import expand_queries
from app.web_wiki_index import WebWikiIndex

from app.bot.bot_stats import record_answer as _record_stat
from app.bot.bot_stats import record_incoming_activity as _record_incoming
from ._utils import (
    _is_triggered_message,
    _rate_limit_dict,
    _rate_limit_queue,
    _rate_limit_state,
    _rate_limit_url_dict,
    _safe_runtime_timestamp,
    _trigger_source,
    _try_reply_manual_qa,
)


async def _try_context_ai_reply(
    *,
    update: Update,
    msg,
    context: ContextTypes.DEFAULT_TYPE,
    settings,
    rl: dict,
    question: str,
    topic_messages,
) -> bool:
    """Отвечает ИИ только если надёжного ответа вики не было."""
    chat_id = update.effective_chat.id if update.effective_chat else msg.chat_id
    if not getattr(settings, "literouter_enabled", False) or not getattr(settings, "literouter_api_key", ""):
        return False

    now = time.time()
    spam_exempt = await user_exempt_from_wiki_reply_spam_limits(update, context)
    last_reply_ts = _safe_runtime_timestamp(
        _rate_limit_dict(rl, "last_reply_ts_by_chat").get(chat_id, 0.0)
    )
    if not spam_exempt and now - last_reply_ts < settings.cooldown_seconds:
        return False

    q = _rate_limit_queue(rl, chat_id)
    cutoff = now - 60.0
    while q and q[0] < cutoff:
        q.popleft()
    if not spam_exempt and len(q) >= settings.max_replies_per_minute:
        return False

    ai_key = "ai:" + hashlib.sha256(question.casefold().strip().encode("utf-8")).hexdigest()
    last_url = _rate_limit_url_dict(rl, chat_id)
    last_ai_ts = _safe_runtime_timestamp(last_url.get(ai_key, 0.0))
    if not spam_exempt and now - last_ai_ts < settings.duplicate_window_seconds:
        return False

    answer, model, models_tried = await generate_contextual_answer(
        settings=settings,
        question=question,
        topic_messages=topic_messages,
    )
    if not answer:
        return False

    body = markdown_to_telegram_html(f"🤖 {answer.strip()}")
    sent = await reply_for_user(
        msg,
        settings,
        body,
        chat_store=context.application.bot_data.get("chat_store"),
        source="ai_context",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        log_kind="ai_context",
        log_extra={
            "model": model,
            "models_tried": models_tried,
            "context_messages": len(topic_messages),
            "topic_id": getattr(msg, "message_thread_id", None),
        },
        log_user_id=msg.from_user.id if msg.from_user else None,
    )
    _record_bot_answer_context(
        context=context,
        chat_id=chat_id,
        bot_message_id=sent.message_id,
        query=question,
        url=None,
    )
    add_to_recent_replies(
        context.application.bot_data,
        question=question,
        answer=answer,
        url="",
        source="ai_context",
        chat_id=chat_id,
    )
    _record_stat(
        context.application.bot_data,
        url="",
        question=question,
        source="ai_context",
        chat_id=chat_id,
        topic_id=getattr(msg, "message_thread_id", None),
        topic="AI по контексту темы",
    )
    if msg.from_user is not None:
        _record_bot_ans(
            context.application.bot_data,
            user_id=msg.from_user.id,
            chat_id=chat_id,
            answer_text=answer,
            topic_id=getattr(msg, "message_thread_id", None),
        )

    _rate_limit_dict(rl, "last_reply_ts_by_chat")[chat_id] = now
    q.append(now)
    last_url[ai_key] = now
    return True


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.exception("Unhandled error while processing update: %s", context.error)

    try:
        app = context.application
        lines = ["Ошибка в обработчике (unhandled)"]

        if isinstance(update, Update):
            try:
                if update.effective_chat:
                    lines.append(f"chat_id={update.effective_chat.id}")
                if update.effective_user:
                    lines.append(f"user_id={update.effective_user.id}")
            except Exception:
                pass

        err = context.error
        if err is not None:
            lines.append(f"{type(err).__name__}: {err}")
            lines.append(traceback.format_exc())

        await notify_ops(app, "\n".join(lines))
    except Exception as e:
        logging.warning("ops_notify from on_error: %s", e)


async def on_any_update(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Диагностика: логируем факт получения любого update, чтобы понять
    приходит ли вообще обычный message в бота.
    """
    try:
        if isinstance(update, Update):
            chat = update.effective_chat
            m = update.effective_message
            # Это единственная точка записи входящих Telegram-сообщений:
            # сохраняем их до фильтров ответа, включая команды, медиа и оффтоп.
            if (update.message or update.channel_post) and chat and m:
                from_user = m.from_user
                text = m.text if m.text is not None else m.caption
                if not (from_user and getattr(from_user, "is_bot", False)):
                    if not (text or "").strip():
                        media_kind = next(
                            (
                                name
                                for name in (
                                    "photo", "video", "document", "audio", "voice",
                                    "animation", "sticker", "video_note", "location", "contact",
                                )
                                if getattr(m, name, None) is not None
                            ),
                            "message",
                        )
                        text = f"[telegram {media_kind}]"
                    chat_store = context.application.bot_data.get("chat_store")
                    if chat_store is not None:
                        try:
                            chat_store.add_telegram_message(
                                chat_id=chat.id,
                                topic_id=m.message_thread_id,
                                telegram_message_id=m.message_id,
                                user_id=from_user.id if from_user else 0,
                                username=from_user.username if from_user else None,
                                first_name=from_user.first_name if from_user else None,
                                text=(text or "").strip(),
                            )
                        except Exception:
                            logging.exception("Не удалось сохранить Telegram-сообщение в общей базе")

            settings = context.application.bot_data.get("settings")
            if not settings or not getattr(settings, "log_decisions", False):
                return

            if chat and m and not chat_topic_in_allowed_lists(
                allowed_chat_ids=settings.allowed_chat_ids,
                allowed_topic_ids=settings.allowed_topic_ids,
                chat_id=chat.id,
                topic_id=m.message_thread_id,
                chat_type=chat.type,
            ):
                return

            kind = (
                "message"
                if update.message
                else "edited_message"
                if update.edited_message
                else "channel_post"
                if update.channel_post
                else "other"
            )

            chat_id = update.effective_chat.id if update.effective_chat else "?"
            uid = update.effective_user.id if update.effective_user else "?"
            txt = None
            reply_mid = None
            reply_from = None
            m = update.effective_message

            if m:
                txt = m.text if m.text is not None else m.caption
                if m.reply_to_message:
                    reply_mid = m.reply_to_message.message_id
                    if m.reply_to_message.from_user:
                        reply_from = m.reply_to_message.from_user.id

            logging.info(
                "update kind=%s chat=%s user=%s has_reply=%s reply_mid=%s reply_from=%s text=%s",
                kind,
                chat_id,
                uid,
                str(bool(m and m.reply_to_message)).lower(),
                reply_mid,
                reply_from,
                (txt or "")[:80],
            )
        else:
            logging.info("update type=%s", type(update).__name__)
    except Exception:
        # не ломаем обработку апдейтов диагностикой
        pass


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message:
        return

    if not update.effective_chat:
        return

    settings = context.application.bot_data["settings"]
    index: WebWikiIndex = context.application.bot_data["wiki_index"]
    rl = _rate_limit_state(context.application.bot_data)

    chat_id = update.effective_chat.id
    msg = update.effective_message
    topic_id = msg.message_thread_id

    answer_context = chat_topic_in_allowed_lists(
        allowed_chat_ids=settings.allowed_chat_ids,
        allowed_topic_ids=settings.allowed_topic_ids,
        chat_id=chat_id,
        topic_id=topic_id,
        chat_type=update.effective_chat.type,
    )
    bot_can_send = False
    if answer_context:
        bot_can_send, _reason = await should_process_incoming_wiki_message(
            context,
            settings,
            update.effective_chat,
            chat_id,
            topic_id,
        )
    can_reply = can_bot_reply_in_context(
        answer_context=answer_context,
        bot_can_send=bot_can_send,
    )

    # В группах часто вопросы прилетают как "text", но иногда как подпись к медиа.
    raw_text = msg.text if msg.text is not None else msg.caption
    text = raw_text.strip() if raw_text else ""

    # Активность чата: считаем все входящие сообщения группы, даже если бот
    # не может отвечать в этой теме. Ограничения темы относятся только к ответу.
    try:
        from_user = msg.from_user
        if from_user is None or not getattr(from_user, "is_bot", False):
            _record_incoming(
                context.application.bot_data,
                user_id=from_user.id if from_user else None,
                username=from_user.username if from_user else None,
                first_name=from_user.first_name if from_user else None,
                chat_id=chat_id,
                topic_id=topic_id,
                track_daily=True,
            )
    except Exception:
        logging.exception("Не удалось обработать входящее Telegram-сообщение")

    if not text:
        return

    # Контекст пользователя: запись сообщения + обогащение запроса контекстом диалога.
    _ctx_uid = msg.from_user.id if msg.from_user else None

    if _ctx_uid is not None:
        _record_user_msg(
            context.application.bot_data,
            user_id=_ctx_uid,
            chat_id=chat_id,
            topic_id=topic_id,
            text=text,
        )
        _ctx_text = _enrich_ctx_query(
            context.application.bot_data,
            user_id=_ctx_uid,
            chat_id=chat_id,
            topic_id=topic_id,
            query=text,
        )
    else:
        _ctx_text = text

    # Язык ответа: определяем по языку сообщения/пользователя.
    user_lang_code = msg.from_user.language_code if (msg.from_user and getattr(msg.from_user, "language_code", None)) else None
    lang = _detect_user_lang(text=text, user_lang_code=user_lang_code)
    context.application.bot_data["last_user_lang"] = lang

    # Если это reply на уточняющий вопрос бота — обработаем отдельно;
    # затем — поправка модели reply на любой ответ бота в той же «сессии».
    if settings.clarify_enabled:
        handled = await _maybe_handle_clarification_followup(update, context)
        if handled:
            return
        if await _maybe_handle_clarify_correction_followup(update, context):
            return

    # Базовая диагностика: после clarify (там логируется полный combined-текст).
    if settings.log_decisions:
        uid = msg.from_user.id if msg.from_user else "?"
        rmid = msg.reply_to_message.message_id if msg.reply_to_message else None
        rfrom = msg.reply_to_message.from_user.id if (msg.reply_to_message and msg.reply_to_message.from_user) else None
        log_seen_message(
            chat_id=chat_id,
            user_id=uid,
            msg=msg,
            has_reply=bool(msg.reply_to_message),
            reply_mid=rmid,
            reply_from=rfrom,
            text=text,
        )

    if settings.log_all_messages:
        logging.info(
            "Входящее сообщение chat=%s user=%s: %s",
            chat_id,
            msg.from_user.id if msg.from_user else "?",
            text[:LOG_MIRROR_TEXT_MAX],
        )

    # Классификация может понадобиться двум gate-ам ниже; не считаем её дважды.
    looks_like_question: bool | None = None
    triggered = False

    # В группах: на вопросы отвечаем без @; @ или reply нужны для прочих сообщений (если REQUIRE_TRIGGER).
    if can_reply and settings.require_trigger:
        bot_username = context.application.bot_data.get("bot_username")
        bot_id = context.application.bot_data.get("bot_id")
        triggered = _is_triggered_message(update, bot_username=bot_username, bot_id=bot_id) or _reply_is_expected_by_bot(
            update, context
        )
        if not triggered:
            looks_like_question = index.looks_like_question(text)

    # Не отвечаем на команды и свои же/сервисные сообщения.
    if text.startswith("/"):
        if settings.log_decisions:
            log_skip(chat_id, "slash_command", msg=msg)
        return

    if _is_marketplace_promo_message(text):
        if settings.log_decisions:
            log_skip(chat_id, "marketplace_promo", msg=msg)
        return

    if _topic_is_marketplace_commerce_intent(text):
        if settings.log_decisions:
            log_skip(chat_id, "marketplace_commerce", msg=msg)
        return

    if _is_conversational_chatter(text):
        if settings.log_decisions:
            log_skip(chat_id, "conversational_chatter", msg=msg)
        return

    ai_question_decision: bool | None = None
    if can_reply:
        ai_question_decision = await classify_message_as_question(settings=settings, text=text)
        if ai_question_decision is False:
            if settings.log_decisions:
                log_skip(chat_id, "ai_not_a_question", msg=msg)
            return
        if ai_question_decision is True:
            looks_like_question = True

    if settings.questions_only:
        if looks_like_question is None:
            looks_like_question = index.looks_like_question(text)
        if not looks_like_question:
            if settings.log_decisions:
                log_skip(chat_id, "not_a_question", msg=msg)
            return

    if can_reply and settings.require_trigger and not triggered and ai_question_decision is None and not looks_like_question:
        if settings.log_decisions:
            log_skip(chat_id, "not_triggered", msg=msg)
        return

    # Вне настроенного контекста отвечать нельзя, но вопрос сохраняем в общей очереди.
    # Болтовню и реплики переписки не пишем: локальная эвристика вопроса без AI-вызова.
    if not can_reply:
        if looks_like_question is None and not index.looks_like_question(text):
            if settings.log_decisions:
                log_skip(chat_id, "collect_not_a_question", msg=msg)
            return
        add_missed_question(text=text, score=None, best_url=None, chat_id=chat_id)
        if settings.log_decisions:
            log_skip(chat_id, "collect_only", msg=msg)
        return

    topic_messages = []
    chat_store = context.application.bot_data.get("chat_store")
    if chat_store is not None and getattr(msg, "message_id", None) is not None:
        try:
            topic_messages = chat_store.list_recent_topic_messages(
                chat_id,
                topic_id,
                before_telegram_message_id=msg.message_id,
                limit=50,
            )
        except Exception:
            logging.exception("Не удалось получить контекст текущей темы")

    # Короткий "help" без контекста — просим уточнить, вместо бессмысленного поиска.
    if _is_generic_help_without_context(text):
        help_text = _t(lang, "generic_help")
        sent_help = await msg.reply_text(help_text, disable_web_page_preview=True)
        record_sent_bot_message(
            msg,
            sent_help,
            chat_store=context.application.bot_data.get("chat_store"),
            text=help_text,
            source="generic_help",
        )
        log_bot_reply_for_message(
            "generic_help_clarify",
            msg=msg,
            reply_text=help_text,
            sent=sent_help,
            user_id=msg.from_user.id if msg.from_user else None,
        )
        return

    if await _maybe_reply_printer_design_vs_question(
        msg,
        question=text,
        chat_id=chat_id,
        settings=settings,
        user_id=msg.from_user.id if msg.from_user else None,
        chat_store=context.application.bot_data.get("chat_store"),
    ):
        return

    # Точный ручной ответ (FAQ) важнее уточнения модели: куратор уже решил, что отвечать.
    if await _try_reply_manual_qa(
        update,
        msg,
        context=context,
        query_text=text,
        chat_id=chat_id,
        uid=msg.from_user.id if msg.from_user else None,
        lang=lang,
        settings=settings,
        log_kind="manual_qa_message",
        rl=rl,
        apply_rate_limit=True,
        ephemeral_slash_user_msg=None,
    ):
        return

    is_err = _is_error_code_query(text)
    code = _extract_error_code(text)

    if is_err and code:
        candidates = _error_code_candidates(index, code)

        if not candidates:
            # fallback: отдельный каталог ошибок из /en/error-codes + ручные доп. записи
            catalog: dict[str, ErrorCodeInfo] = context.application.bot_data.get("error_codes_catalog", {})
            info = catalog.get(code) if isinstance(catalog, dict) else None

            if info:
                formatted = await _format_error_code_info_ru(context=context, info=info)
                sent = await reply_for_user(
                    msg,
                    settings,
                    formatted,
                    chat_store=context.application.bot_data.get("chat_store"),
                    source="error_code",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    log_kind="error_code_text",
                    log_extra={"code": code},
                    log_user_id=msg.from_user.id if msg.from_user else None,
                )
                _record_bot_answer_context(
                    context=context,
                    chat_id=chat_id,
                    bot_message_id=sent.message_id,
                    query=text,
                    url=None,
                )
                return

            if settings.log_decisions:
                log_skip(chat_id, "error_code_not_found", msg=msg, code=code)
            return

        best_doc = _pick_error_code_doc(index, code, context_text=text)
        best_score = 100 if best_doc else -1

        if best_doc is None:
            if await _try_send_error_code_clarify(
                msg=msg,
                context=context,
                chat_id=chat_id,
                text=text,
                code=code,
                candidates=candidates,
                settings=settings,
            ):
                return

            # Если не смогли выбрать и уточнение не отправили — молчим.
            if settings.log_decisions:
                log_skip(chat_id, "error_code_ambiguous", msg=msg, code=code)
            return

    else:
        variants = expand_queries(_ctx_text) if settings.ru_layer_enabled else [_ctx_text]
        best_doc, best_score = _search_best_with_model_bias(
            index, variants, context_text=_ctx_text, topic_for_keywords=_ctx_text
        )

    if not best_doc:
        if await _try_context_ai_reply(
            update=update,
            msg=msg,
            context=context,
            settings=settings,
            rl=rl,
            question=text,
            topic_messages=topic_messages,
        ):
            return
        if not is_err:
            add_missed_question(text=text, score=None, best_url=None, chat_id=chat_id)
        if settings.log_decisions:
            if is_err and code:
                log_skip(chat_id, "error_code_not_found", msg=msg, code=code)
            else:
                log_skip(chat_id, "no_results", msg=msg, docs=index.doc_count)
        return

    if best_score < settings.min_score:
        # Для кодов ошибок: либо находим точную страницу по коду, либо молчим (без уточнений).
        if is_err:
            if settings.log_decisions:
                log_skip(chat_id, "error_code_not_found", msg=msg, score=best_score, min=settings.min_score, url=best_doc.url)
            return

        clarify_low = await _try_send_printer_clarify(
            msg=msg,
            context=context,
            chat_id=chat_id,
            text=text,
            best_doc=best_doc,
            best_score=best_score,
            settings=settings,
            require_score_floor=True,
            score_floor=settings.clarify_min_score,
        )

        if clarify_low in ("sent", "blocked"):
            return

        if await _try_context_ai_reply(
            update=update,
            msg=msg,
            context=context,
            settings=settings,
            rl=rl,
            question=text,
            topic_messages=topic_messages,
        ):
            return

        add_missed_question(
            text=text,
            score=best_score,
            best_url=best_doc.url if best_doc else None,
            chat_id=chat_id,
        )

        if settings.log_decisions:
            log_skip(
                chat_id,
                "low_score",
                msg=msg,
                score=best_score,
                min=settings.min_score,
                url=best_doc.url,
            )
        return

    clarify_hi = await _try_send_printer_clarify(
        msg=msg,
        context=context,
        chat_id=chat_id,
        text=text,
        best_doc=best_doc,
        best_score=best_score,
        settings=settings,
        require_score_floor=False,
        score_floor=0,
    )

    if clarify_hi in ("sent", "blocked"):
        return

    url = best_doc.url

    if not _response_wiki_url_acceptable(text, url):
        # Для кодов ошибок не шлём "нет гайда" — просто молчим.
        if is_err:
            if settings.log_decisions:
                log_skip(chat_id, "error_code_not_found", msg=msg, url=url)
            return

        # Слово «ошибка» без кода — не отвечаем «нет гайда» по разделу error-codes.
        if "/error-codes" in url.lower() and not _is_error_code_query(text):
            if settings.log_decisions:
                log_skip(chat_id, "error_codes_topic_mismatch", msg=msg, url=url)
            return

        await _reply_no_guide_for_model(
            msg,
            context=context,
            chat_id=chat_id,
            settings=settings,
            user_id=msg.from_user.id if msg.from_user else None,
            best_url=url,
            hints=_model_slug_hints(text),
        )
        return

    wiki_relevance = await judge_wiki_relevance(
        settings=settings,
        question=text,
        document=best_doc,
    )
    if wiki_relevance is False:
        if await _try_context_ai_reply(
            update=update,
            msg=msg,
            context=context,
            settings=settings,
            rl=rl,
            question=text,
            topic_messages=topic_messages,
        ):
            return
        add_missed_question(text=text, score=best_score, best_url=None, chat_id=chat_id)
        if settings.log_decisions:
            log_skip(chat_id, "wiki_not_relevant", msg=msg, score=best_score, url=url)
        return

    # ---- антиспам (на чат); админы чата и allowlist — без ограничений ----
    now = time.time()
    spam_exempt = await user_exempt_from_wiki_reply_spam_limits(update, context)

    last_reply_ts = _safe_runtime_timestamp(
        _rate_limit_dict(rl, "last_reply_ts_by_chat").get(chat_id, 0.0)
    )
    if not spam_exempt and now - last_reply_ts < settings.cooldown_seconds:
        if settings.log_decisions:
            logging.info("skip chat=%s reason=cooldown", chat_id)
        return

    q = _rate_limit_queue(rl, chat_id)
    cutoff = now - 60.0
    while q and q[0] < cutoff:
        q.popleft()

    if not spam_exempt and len(q) >= settings.max_replies_per_minute:
        if settings.log_decisions:
            logging.info("skip chat=%s reason=rate_limit", chat_id)
        return

    last_url = _rate_limit_url_dict(rl, chat_id)
    last_url_ts = _safe_runtime_timestamp(last_url.get(url, 0.0))
    if not spam_exempt and now - last_url_ts < settings.duplicate_window_seconds:
        if settings.log_decisions:
            log_skip(chat_id, "duplicate", msg=msg, url=url)
        return

    reply = format_wiki_card(
        lang=context.application.bot_data.get("last_user_lang") or "ru",
        header_key="already_in_wiki",
        title=best_doc.title,
        url=url,
        score=best_score,
    )

    sent = await reply_for_user(
        msg,
        settings,
        reply,
        chat_store=context.application.bot_data.get("chat_store"),
        source="wiki",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=False,
        log_kind="wiki",
        log_extra={
            "score": best_score,
            "url": url,
            "trigger": _trigger_source(update, context),
            "model": "+".join(sorted(_model_slug_hints(text))) or None,
        },
        log_user_id=msg.from_user.id if msg.from_user else None,
    )

    _record_bot_answer_context(
        context=context,
        chat_id=chat_id,
        bot_message_id=sent.message_id,
        query=text,
        url=url,
    )

    add_to_recent_replies(
        context.application.bot_data,
        question=text,
        answer=best_doc.title,
        url=url,
        source="wiki",
        chat_id=chat_id,
    )

    _record_stat(
        context.application.bot_data,
        url=url,
        question=text,
        source="wiki",
        chat_id=chat_id,
        topic_id=topic_id,
        topic=best_doc.title,
    )

    if _ctx_uid is not None:
        _record_bot_ans(
            context.application.bot_data,
            user_id=_ctx_uid,
            chat_id=chat_id,
            answer_text=best_doc.title,
            url=url,
            topic_id=topic_id,
        )

    # фиксируем отправку после успешного ответа
    _rate_limit_dict(rl, "last_reply_ts_by_chat")[chat_id] = now
    q.append(now)
    last_url[url] = now
