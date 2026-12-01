"""Markdown → HTML для Telegram-сообщений.

Бот отправляет ответы plain-текстом или с ParseMode.HTML. Модели ИИ и
справочники конструкции иногда возвращают markdown (``**жирный**``,
``*курсив*``, ```` `код` ````, ``[текст](url)``) — без конвертации он
попадает в чат буквально, со звёздочками.

``markdown_to_telegram_html`` экранирует HTML-спецсимволы, защищает URL
от случайной разметки и конвертирует базовый markdown. Если разметка
некорректна (незакрытые/пересекающиеся пары) — возвращается
экранированный plain-текст без тегов, чтобы Telegram не отклонил отправку.
"""
from __future__ import annotations

import html
import re

# URL-ы прячем до конвертации, чтобы ``_``/``*`` в адресах не превратились в курсив.
_URL_RE = re.compile(r"https?://[^\s<>\"`)\]]+", re.IGNORECASE)

_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(\x00URL(\d+)\x00\)")
_PRE_RE = re.compile(r"```[ \t]*(?:[a-zA-Z0-9_+\-]*[ \t]*\n)?(.*?)```", re.DOTALL)
_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)
_ITALIC_STAR_RE = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_ITALIC_UNDER_RE = re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")

# Порядок важен: сперва блочные, затем парные инлайн-разметки.
_INLINE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_CODE_RE, r"<code>\1</code>"),
    (_BOLD_RE, r"<b>\1</b>"),
    (_ITALIC_STAR_RE, r"<i>\1</i>"),
    (_ITALIC_UNDER_RE, r"<i>\1</i>"),
)

_ALLOWED_TAGS = {"b", "i", "u", "s", "code", "pre", "a"}
_TAG_RE = re.compile(r"<(/?)(b|i|u|s|code|pre|a)(\s[^>]*)?/?>")

_URL_PLACEHOLDER_PREFIX = "\x00URL"
_URL_PLACEHOLDER_RE = re.compile(r"\x00URL(\d+)\x00")


def _strip_generated_tags(text: str) -> str:
    """Fallback: убрать сгенерированные теги, оставив экранированный текст."""
    return _TAG_RE.sub("", text)


def _tags_balanced(text: str) -> bool:
    """True, если все сгенерированные теги корректно вложены и закрыты."""
    stack: list[str] = []
    for match in _TAG_RE.finditer(text):
        closing, tag = match.group(1) == "/", match.group(2)
        if tag not in _ALLOWED_TAGS:
            return False
        if match.group(0).rstrip().endswith("/>"):
            continue  # самозакрытый тег — допустим всегда
        if not closing:
            stack.append(tag)
        elif not stack or stack.pop() != tag:
            return False
    return not stack


def markdown_to_telegram_html(text: str) -> str:
    """Markdown-подобный текст → безопасный HTML для Telegram (ParseMode.HTML).

    Экранирует ``&``, ``<``, ``>``, конвертирует ``**жирный**``,
    ``*курсив*`` / ``_курсив_``, ```` `код` ````, `` ```блоки``` `` и
    ``[текст](url)``. При некорректной разметке возвращает экранированный
    plain-текст без тегов (звёздочки при этом сохраняются как символы —
    только в деградированном случае незакрытой пары).
    """
    if not text:
        return ""

    # 1. URL-ы → плейсхолдеры (сырые, экранируем при подстановке).
    raw_urls: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        raw_urls.append(match.group(0))
        return f"{_URL_PLACEHOLDER_PREFIX}{len(raw_urls) - 1}\x00"

    protected = _URL_RE.sub(_stash, text)

    # 2. Экранируем спецсимволы HTML.
    protected = html.escape(protected, quote=False)

    # 3. Ссылки: [текст](url) → <a href="url">текст</a> (плейсхолдер внутри url).

    def _link(match: re.Match[str]) -> str:
        label = match.group(1)
        idx = int(match.group(2))
        href = html.escape(raw_urls[idx], quote=True)
        return f'<a href="{href}">{label}</a>'

    protected = _MD_LINK_RE.sub(_link, protected)

    # 4. Блочный код, затем инлайн-разметка.
    protected = _PRE_RE.sub(lambda m: f"<pre>{m.group(1)}</pre>", protected)
    for pattern, replacement in _INLINE_RULES:
        protected = pattern.sub(replacement, protected)

    # 5. Некорректная разметка → безопасный plain-текст.
    if not _tags_balanced(protected):
        protected = _strip_generated_tags(protected)

    # 6. Возвращаем URL-ы: в href уже экранированы, в тексте экранируем здесь.
    def _restore(match: re.Match[str]) -> str:
        return html.escape(raw_urls[int(match.group(1))], quote=False)

    return _URL_PLACEHOLDER_RE.sub(_restore, protected)
