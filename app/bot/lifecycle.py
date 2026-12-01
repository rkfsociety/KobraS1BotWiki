"""Точка входа: логирование, Application, индексация вики, polling."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import psutil

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from telegram import Update
from telegram.ext import (
    Application,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    TypeHandler,
    filters,
)

from app.bot.error_display import _load_manual_error_codes
from app.bot.git_autopull import git_sync_from_remote, project_repo_root, schedule_restart_after_pull
from app.bot.chat_store import shared_chat_store
from app.bot.handlers import (
    cmd_admincheck,
    cmd_app,
    cmd_error,
    cmd_fix,
    cmd_help,
    cmd_id,
    cmd_ping,
    cmd_qaadd,
    cmd_qadel,
    cmd_qalist,
    cmd_stats,
    cmd_status,
    cmd_update,
    cmd_wiki,
    cmd_ii,
    cmd_ban,
    cmd_clearwarns,
    cmd_del,
    cmd_kick,
    cmd_mute,
    cmd_pin,
    cmd_unban,
    cmd_unmute,
    cmd_unpin,
    cmd_unwarn,
    cmd_warn,
    cmd_warnings,
    on_any_update,
    on_channel_command,
    on_chat_member_updated,
    on_error,
    on_left_chat_member_service,
    on_message,
    on_pinned_message,
)
from app.bot.manual_qa import load_manual_qa_store
from app.bot.reply_logging import load_recent_replies
from app.bot.state_store import migrate_legacy_states
from app.bot.admin_activity import flush_admin_activity, load_admin_activity
from app.bot.moderation import flush_moderation_store, load_moderation_store
from app.bot.bot_stats import flush_bot_stats, load_bot_stats
from app.bot.command_menu import configure_command_menu
from app.bot.daily_stats import DAILY_STATS_SEND_TIME, configured_daily_stats_chat_ids, send_daily_stats
from app.bot.literouter import LiteRouterError, get_literouter_models, refresh_literouter_model_order
from app.bot.panel_login import cmd_start
from app.bot.reactions import on_message_reaction
from app.bot.ops_notify import notify_ops
from app.bot.review_mention import record_outgoing_bot_message
from app.bot.telegram_log_mirror import attach_telegram_log_mirror, flush_telegram_log_mirror
from app.bot.stores import _load_clarify_store, _load_fix_store, flush_answer_ctx_store
from app.bot.wiki_reindex import SitemapMonitor, WikiReindexer
from app.config import Settings, load_environment_files, load_settings
from app.error_codes_catalog import ensure_error_codes_catalog, merge_manual_overrides
from app.resource_limits import apply_posix_virtual_memory_limit_mb
from app.web_wiki_index import WebWikiIndex, WebWikiIndexer

LITEROUTER_MODEL_REFRESH_SECONDS = 60 * 60

# Предупреждение о неудачном обновлении логируем только при смене состояния,
# чтобы при недоступности провайдера не спамить лог-группу каждый час.
_literouter_refresh_last_failed: bool = False


async def _refresh_literouter_models(settings: Settings) -> None:
    global _literouter_refresh_last_failed

    if not settings.literouter_enabled or not settings.literouter_api_key:
        return
    previous = get_literouter_models(settings)
    try:
        refreshed = await refresh_literouter_model_order(settings)
    except LiteRouterError as exc:
        if not _literouter_refresh_last_failed:
            logging.warning("Не удалось обновить список моделей LiteRouter: %s", exc)
            _literouter_refresh_last_failed = True
        return
    _literouter_refresh_last_failed = False
    previous_set = set(previous)
    refreshed_set = set(refreshed)
    added = [model for model in refreshed if model not in previous_set]
    removed = [model for model in previous if model not in refreshed_set]
    if added or removed:
        parts = []
        if added:
            parts.append("+ " + ", ".join(added))
        if removed:
            parts.append("- " + ", ".join(removed))
        logging.info(
            "Список моделей LiteRouter обновлён (%d → %d): %s",
            len(previous),
            len(refreshed),
            "; ".join(parts),
        )
    # Полный порядок моделей — только в DEBUG: в лог-группу (INFO+) не уходит.
    logging.debug("Порядок моделей LiteRouter: %s", ", ".join(refreshed))


async def refresh_literouter_models_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ежечасно актуализирует доступные модели LiteRouter."""
    settings = context.application.bot_data.get("settings")
    if settings is not None:
        await _refresh_literouter_models(settings)


def _schedule_literouter_model_refresh(application: Application, settings: Settings) -> None:
    if not settings.literouter_enabled or not settings.literouter_api_key:
        return
    application.bot_data["literouter_models_job"] = application.job_queue.run_repeating(
        refresh_literouter_models_job,
        interval=LITEROUTER_MODEL_REFRESH_SECONDS,
        first=LITEROUTER_MODEL_REFRESH_SECONDS,
        name="literouter_models_refresh",
    )
    logging.info("Список моделей LiteRouter будет обновляться каждый час")


def _restore_clarify_pending(store: object) -> dict[tuple[int, int], dict]:
    """Восстанавливает только корректные записи уточнений из JSON-store."""
    if not isinstance(store, dict):
        return {}
    pending: dict[tuple[int, int], dict] = {}
    for key, value in store.items():
        if not isinstance(value, dict):
            continue
        try:
            chat_s, user_s = str(key).split(":", 1)
            pending[(int(chat_s), int(user_s))] = value
        except (TypeError, ValueError):
            continue
    return pending


def _process_is_alive(pid: int) -> bool:
    """Проверяет PID без опасного для Windows ``os.kill(pid, 0)``."""
    if os.name == "nt":
        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        raise
    except OSError:
        return False
    return True


def _ensure_lock_available(lock_path: Path) -> None:
    """Проверяет lock-файл, не позволяя второму процессу поглотить ошибку запуска."""
    if not lock_path.exists():
        return
    try:
        old_pid = int(lock_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError, UnicodeError):
        return
    try:
        process_is_alive = _process_is_alive(old_pid)
    except PermissionError as exc:
        raise RuntimeError(f"Не удалось проверить процесс из bot.lock (pid={old_pid}).") from exc
    if not process_is_alive:
        return
    raise RuntimeError(f"Похоже, бот уже запущен (pid={old_pid}). Остановите старый процесс и запустите снова.")


def _acquire_process_lock(lock_path: Path) -> int:
    """Атомарно занимает lock-файл и удерживает его до завершения процесса."""
    _ensure_lock_available(lock_path)
    try:
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise RuntimeError(f"Не удалось открыть bot.lock: {exc}") from exc
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, str(os.getpid()).encode("ascii"))
        return lock_fd
    except BlockingIOError as exc:
        os.close(lock_fd)
        raise RuntimeError("Похоже, бот уже запущен (lock занят другим процессом).") from exc
    except OSError as exc:
        os.close(lock_fd)
        raise RuntimeError(f"Не удалось занять bot.lock: {exc}") from exc


def _register_handlers(app: Application) -> None:
    """Регистрирует Telegram-обработчики в порядке, используемом ботом."""
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("admincheck", cmd_admincheck))
    app.add_handler(CommandHandler("app", cmd_app))
    app.add_handler(CommandHandler("wiki", cmd_wiki))
    app.add_handler(CommandHandler("ii", cmd_ii))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("error", cmd_error))
    app.add_handler(CommandHandler("fix", cmd_fix))
    app.add_handler(CommandHandler("qaadd", cmd_qaadd))
    app.add_handler(CommandHandler("qalist", cmd_qalist))
    app.add_handler(CommandHandler("qadel", cmd_qadel))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("unban", cmd_unban))
    app.add_handler(CommandHandler("kick", cmd_kick))
    app.add_handler(CommandHandler("mute", cmd_mute))
    app.add_handler(CommandHandler("unmute", cmd_unmute))
    app.add_handler(CommandHandler("warn", cmd_warn))
    app.add_handler(CommandHandler("unwarn", cmd_unwarn))
    app.add_handler(CommandHandler("warnings", cmd_warnings))
    app.add_handler(CommandHandler("clearwarns", cmd_clearwarns))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("pin", cmd_pin))
    app.add_handler(CommandHandler("unpin", cmd_unpin))
    # В канале команды приходят как channel_post — CommandHandler их не видит.
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POSTS & filters.COMMAND, on_channel_command))
    app.add_handler(TypeHandler(Update, on_any_update), group=-1)
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION), on_message))
    app.add_handler(ChatMemberHandler(on_chat_member_updated, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left_chat_member_service))
    app.add_handler(MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, on_pinned_message))
    app.add_handler(MessageReactionHandler(on_message_reaction))
    app.add_error_handler(on_error)


def main() -> None:
    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "bot.log"

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    # В консоль (окно)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)

    # В файл с ротацией (чтобы не разрастался бесконечно)
    fh = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    logging.info("Лог-файл: %s", log_path.resolve())
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Сначала секреты, затем обычная конфигурация; переменные окружения процесса имеют приоритет.
    load_environment_files()

    settings = load_settings()

    log_mirror_handler = attach_telegram_log_mirror(root=root, settings=settings)
    if log_mirror_handler is not None:
        logging.info(
            "Зеркало лога в Telegram: chat_id=%s, уровень=%s, интервал=%ss",
            settings.ops_notify_chat_id,
            logging.getLevelName(settings.ops_log_mirror_level),
            settings.ops_log_mirror_interval_seconds,
        )

    # До загрузки тяжёлого кэша индекса — лимит виртуальной памяти (POSIX), см. MEMORY_LIMIT_MB.
    apply_posix_virtual_memory_limit_mb(settings.memory_limit_mb)

    # Простейший лок-файл, чтобы не запустить 2 экземпляра polling одновременно.
    # Храним рядом с кэшем, чтобы путь был "рядом с ботом", а не где-то в системных папках.
    lock_path = Path(settings.cache_path).resolve().parent / "bot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = _acquire_process_lock(lock_path)

    wiki_index = WebWikiIndex.empty()
    indexer = WebWikiIndexer(
        index=wiki_index,
        cache_path=settings.cache_path,
        state_path=settings.state_path,
        sitemap_url=settings.wiki_sitemap_url,
        base_url=settings.wiki_base_url,
        max_pages=settings.wiki_max_pages,
        extra_urls=settings.extra_wiki_urls,
        refresh_hours=settings.wiki_refresh_hours,
    )
    indexer.load_cached_docs()

    app = Application.builder().token(settings.telegram_bot_token).build()
    app.bot_data["settings"] = settings
    app.bot_data["chat_store"] = shared_chat_store()
    try:
        migrate_legacy_states()
    except Exception:
        logging.exception("Не удалось мигрировать runtime-state в общую базу")
    if log_mirror_handler is not None:
        app.bot_data["log_mirror_handler"] = log_mirror_handler
    app.bot_data["wiki_index"] = wiki_index
    app.bot_data["wiki_indexer"] = indexer
    git_pull_restart_state: dict[str, str] = {"action": "none", "cmd": ""}
    app.bot_data["git_pull_restart_state"] = git_pull_restart_state
    app.bot_data["git_update_lock"] = asyncio.Lock()
    # восстанавливаем ожидаемые уточнения после перезапуска
    try:
        store = _load_clarify_store()
        app.bot_data["clarify_pending"] = _restore_clarify_pending(store)
    except Exception:
        app.bot_data["clarify_pending"] = {}
    try:
        app.bot_data["manual_qa_entries"] = load_manual_qa_store()
    except Exception:
        app.bot_data["manual_qa_entries"] = []
    # Стор одноразовых кодов входа в веб-панель (общий для бота и потока панели).
    app.bot_data["panel_login_codes"] = {}
    app.bot_data["panel_login_lock"] = threading.Lock()
    _register_handlers(app)

    async def _post_init(application: Application) -> None:
        me = await application.bot.get_me()
        application.bot_data["bot_username"] = me.username
        application.bot_data["bot_id"] = me.id
        await _refresh_literouter_models(settings)
        try:
            await configure_command_menu(application.bot)
            logging.info("Меню команд Telegram настроено")
        except Exception as e:
            logging.warning("Не удалось настроить меню команд Telegram: %s", e)
        # Восстанавливаем ленту последних ответов после перезапуска
        try:
            load_recent_replies(application.bot_data)
        except Exception as _e:
            logging.warning("Не удалось загрузить recent_replies: %s", _e)
        try:
            load_bot_stats(application.bot_data)
        except Exception as _e:
            logging.warning("Не удалось загрузить bot_stats: %s", _e)
        try:
            load_admin_activity(application.bot_data)
        except Exception as _e:
            logging.warning("Не удалось загрузить admin_activity: %s", _e)
        try:
            load_moderation_store(application.bot_data)
        except Exception as _e:
            logging.warning("Не удалось загрузить moderation store: %s", _e)
        # Ссылка на основной event-loop — чтобы веб-панель могла запросить перезапуск.
        application.bot_data["main_loop"] = asyncio.get_running_loop()
        # Каталог ошибок (fallback, если у кода нет отдельной страницы /error-codes/<code>-code)
        try:
            manual = _load_manual_error_codes()
            scraped = await ensure_error_codes_catalog(
                base_url=settings.wiki_base_url,
                cache_path=".cache/error_codes_catalog.json",
                refresh_hours=max(1, int(settings.wiki_refresh_hours)),
            )
            application.bot_data["error_codes_catalog"] = merge_manual_overrides(scraped, manual)
        except Exception as e:
            logging.warning("Не удалось загрузить каталог кодов ошибок: %s", e)
        # Локальные фиксы ссылок (/fix)
        try:
            application.bot_data["fix_store"] = _load_fix_store()
        except Exception as e:
            logging.warning("Не удалось загрузить fix-store: %s", e)
        # Инициализируем мониторинг и переиндексацию вики
        try:
            sitemap_monitor = SitemapMonitor(
                sitemap_url=settings.wiki_sitemap_url,
                cache_dir=Path(settings.cache_path).parent,
            )

            async def notify_reindex(msg: str) -> None:
                """Отправляет уведомление о переиндексации в служебный чат."""
                if settings.ops_notify_chat_id:
                    try:
                        sent = await application.bot.send_message(
                            chat_id=settings.ops_notify_chat_id,
                            text=msg,
                        )
                        record_outgoing_bot_message(
                            application.bot_data.get("chat_store"),
                            sent,
                            chat_id=settings.ops_notify_chat_id,
                            text=msg,
                            source="wiki_reindex",
                        )
                    except Exception as e:
                        logging.warning("Не удалось отправить уведомление переиндексации: %s", e)

            wiki_reindexer = WikiReindexer(
                indexer=application.bot_data["wiki_indexer"],
                notify_callback=notify_reindex,
            )

            application.bot_data["sitemap_monitor"] = sitemap_monitor
            application.bot_data["wiki_reindexer"] = wiki_reindexer

            logging.info("Мониторинг sitemap инициализирован")
        except Exception as e:
            logging.warning("Не удалось инициализировать мониторинг вики: %s", e)
        # Одно сообщение о старте уходит через зеркало лога (startup_ready), без дубля notify_ops.
        try:
            idxr = application.bot_data["wiki_indexer"]
            wix = application.bot_data.get("wiki_index")
            logging.info(
                "startup_ready bot=%s wiki=%d qa=%d codes=%d fix=%d pid=%d index_done=%s",
                me.username or "?",
                wix.doc_count if wix is not None else 0,
                len(application.bot_data.get("manual_qa_entries") or []),
                len(application.bot_data.get("error_codes_catalog") or {}),
                len(application.bot_data.get("fix_store") or {}),
                os.getpid(),
                str(idxr.is_done()).lower(),
            )
        except Exception as e:
            logging.warning("startup_ready: %s", e)
        if application.bot_data.get("log_mirror_handler") is not None:
            interval = max(1, int(settings.ops_log_mirror_interval_seconds))
            application.bot_data["log_mirror_job"] = application.job_queue.run_repeating(
                flush_telegram_log_mirror,
                interval=interval,
                first=1,
                name="log_mirror",
            )

    async def _index_step(context) -> None:
        _ = context
        idxr: WebWikiIndexer = app.bot_data["wiki_indexer"]
        st = app.bot_data["settings"]
        if idxr.is_done():
            # Если уже всё скачано — попытаемся один раз отправить уведомление (если включено).
            if (
                st.notify_on_index_done
                and st.notify_chat_id is not None
                and not idxr.is_done_notified()
            ):
                mention = (st.notify_mention or "").strip()
                snapshot = idxr.status_snapshot()
                text = (
                    "Доступная очередь вики обработана; охват ограничен настройкой WIKI_MAX_PAGES."
                    if snapshot.get("limited")
                    else "Доступная очередь индексации вики обработана."
                )
                if mention:
                    text = f"{mention} {text}"
                try:
                    sent = await app.bot.send_message(chat_id=st.notify_chat_id, text=text)
                    record_outgoing_bot_message(
                        app.bot_data.get("chat_store"),
                        sent,
                        chat_id=st.notify_chat_id,
                        text=text,
                        source="wiki_index",
                    )
                    await asyncio.to_thread(idxr.mark_done_notified)
                    logging.info("Отправлено уведомление о завершении индексации в чат %s", st.notify_chat_id)
                except Exception as e:
                    logging.warning("Не удалось отправить уведомление: %s", e)
            return
        t0 = time.time()
        # step() блокирующий (httpx sync), выполняем в отдельном потоке
        try:
            await asyncio.to_thread(idxr.step, st.index_batch_size)
        except Exception:
            logging.exception("Ошибка фонового шага индексации вики")
            return
        dt = time.time() - t0

        # Если после шага всё закончилось — тоже уведомим.
        if (
            idxr.is_done()
            and st.notify_on_index_done
            and st.notify_chat_id is not None
            and not idxr.is_done_notified()
        ):
            mention = (st.notify_mention or "").strip()
            snapshot = idxr.status_snapshot()
            text = (
                "Доступная очередь вики обработана; охват ограничен настройкой WIKI_MAX_PAGES."
                if snapshot.get("limited")
                else "Доступная очередь индексации вики обработана."
            )
            if mention:
                text = f"{mention} {text}"
            try:
                sent = await app.bot.send_message(chat_id=st.notify_chat_id, text=text)
                record_outgoing_bot_message(
                    app.bot_data.get("chat_store"),
                    sent,
                    chat_id=st.notify_chat_id,
                    text=text,
                    source="wiki_index",
                )
                await asyncio.to_thread(idxr.mark_done_notified)
                logging.info("Отправлено уведомление о завершении индексации в чат %s", st.notify_chat_id)
            except Exception as e:
                logging.warning("Не удалось отправить уведомление: %s", e)

        # Job остаётся активной для следующего планового цикла.
        if idxr.is_done():
            return

        if not st.auto_tune_indexer:
            return

        # Автоподстройка интервала: если шаг занимает почти весь интервал — увеличиваем.
        # Если шаг очень быстрый — слегка уменьшаем (но не ниже минимума).
        cur = float(app.bot_data.get("index_interval_current", st.index_interval_seconds))
        new = cur
        if dt > cur * 0.9:
            new = min(float(st.index_interval_max_seconds), max(cur, dt * 1.5))
        elif dt < cur * 0.25:
            new = max(float(st.index_interval_min_seconds), cur * 0.8)

        # Если интервал меняется заметно — пересоздаём job.
        if abs(new - cur) >= 2.0:
            app.bot_data["index_interval_current"] = new
            job = app.bot_data.get("index_job")
            try:
                if job:
                    job.schedule_removal()
            except Exception:
                pass
            app.bot_data["index_job"] = app.job_queue.run_repeating(
                _index_step,
                interval=int(round(new)),
                first=int(round(new)),
                name="index_step",
            )
            logging.info("Автоподстройка: шаг %.1fs -> новый интервал %ss", dt, int(round(new)))

    async def _check_wiki_updates(context: ContextTypes.DEFAULT_TYPE) -> None:
        """Периодически проверяет sitemap на изменения."""
        _ = context
        monitor = app.bot_data.get("sitemap_monitor")
        reindexer = app.bot_data.get("wiki_reindexer")

        if not monitor or not reindexer:
            return

        try:
            await reindexer.reindex_if_needed(monitor, force=False)
        except Exception as e:
            logging.error("Ошибка при проверке обновлений вики: %s", e)

    # Периодически докачиваем новые страницы, прогресс сохраняется в .cache/
    app.bot_data["index_interval_current"] = float(settings.index_interval_seconds)
    app.bot_data["index_job"] = app.job_queue.run_repeating(
        _index_step,
        interval=settings.index_interval_seconds,
        first=1,
        name="index_step",
    )

    # Проверка обновлений вики по sitemap
    wiki_check_interval = getattr(settings, "wiki_check_interval_seconds", 3600)
    if wiki_check_interval > 0:
        app.bot_data["wiki_check_job"] = app.job_queue.run_repeating(
            _check_wiki_updates,
            interval=wiki_check_interval,
            first=min(300, wiki_check_interval),
            name="check_wiki_updates",
        )
        logging.info("Автопроверка обновлений вики: каждые %s секунд", wiki_check_interval)

    async def _git_autopull_job(context: ContextTypes.DEFAULT_TYPE) -> None:
        application = context.application
        st: Settings = application.bot_data["settings"]
        if not st.git_autopull_enabled:
            return
        lock = application.bot_data.get("git_update_lock")
        if lock is None:
            return
        async with lock:
            repo = project_repo_root()
            try:
                updated, msg = await asyncio.to_thread(
                    git_sync_from_remote,
                    repo=repo,
                    remote=st.git_autopull_remote,
                    branch=st.git_autopull_branch,
                    hard_reset=st.git_autopull_hard_reset,
                )
            except Exception as e:
                logging.warning("git autopull: %s", e)
                await notify_ops(application, f"git autopull: исключение при git\n{type(e).__name__}: {e}")
                return
            if not updated:
                if st.log_decisions and msg and msg != "уже актуально":
                    logging.debug("git autopull: %s", msg)
                return
            logging.info("git autopull: %s — перезапуск", msg)
            await schedule_restart_after_pull(
                application=application,
                git_pull_restart_state=application.bot_data["git_pull_restart_state"],
                restart_command=st.git_restart_command,
                log_tag="git autopull",
            )

    if settings.git_autopull_enabled:
        app.bot_data["git_autopull_job"] = app.job_queue.run_repeating(
            _git_autopull_job,
            interval=settings.git_autopull_interval_seconds,
            first=min(120, settings.git_autopull_interval_seconds),
            name="git_autopull",
        )
        logging.info(
            "Автообновление из git: каждые %s с, %s/%s, режим=%s",
            settings.git_autopull_interval_seconds,
            settings.git_autopull_remote,
            settings.git_autopull_branch,
            "reset --hard (как на GitHub)" if settings.git_autopull_hard_reset else "ff-only",
        )

    daily_stats_chat_ids = configured_daily_stats_chat_ids(settings)
    if daily_stats_chat_ids:
        app.bot_data["daily_stats_job"] = app.job_queue.run_daily(
            send_daily_stats,
            time=DAILY_STATS_SEND_TIME,
            name="daily_stats",
        )
        logging.info(
            "Ежедневная статистика групп: %s чатов, отправка в General в 00:05 Europe/Kaliningrad",
            len(daily_stats_chat_ids),
        )

    _schedule_literouter_model_refresh(app, settings)

    app.post_init = _post_init  # type: ignore[attr-defined]

    # Веб-панель администратора (фоновый поток, тот же процесс). Включается через PANEL_*.
    try:
        from app.web_panel import start_web_panel

        panel = start_web_panel(app, settings)
        if panel is not None:
            app.bot_data["web_panel"] = panel
    except Exception as e:
        logging.warning("Не удалось запустить веб-панель: %s", e)

    # Важно: после перезапуска не "догоняем" накопившиеся сообщения.
    # Telegram отдаёт накопленные updates при polling — drop_pending_updates их сбрасывает.
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

    # Последний throttled-save мог быть меньше минуты назад — не оставляем его в памяти.
    try:
        flush_bot_stats(app.bot_data)
    except Exception as e:
        logging.warning("Не удалось сохранить bot_stats перед остановкой: %s", e)
    try:
        flush_admin_activity(app.bot_data)
    except Exception as e:
        logging.warning("Не удалось сохранить admin_activity перед остановкой: %s", e)
    try:
        flush_moderation_store(app.bot_data)
    except Exception as e:
        logging.warning("Не удалось сохранить moderation store перед остановкой: %s", e)
    try:
        flush_answer_ctx_store(app.bot_data)
    except Exception as e:
        logging.warning("Не удалось сохранить answer_ctx_store перед остановкой: %s", e)

    if git_pull_restart_state.get("action") == "exec":
        try:
            os.close(lock_fd)
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        repo = project_repo_root()
        os.chdir(str(repo))
        os.execv(sys.executable, [sys.executable, "-m", "app.bot"])
    if git_pull_restart_state.get("action") == "subprocess":
        sys.exit(0)
