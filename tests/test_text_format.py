"""Тесты markdown → Telegram HTML (app/bot/text_format.py)."""
from __future__ import annotations

from app.bot.text_format import markdown_to_telegram_html, _tags_balanced


class TestBoldItalicCode:
    def test_bold_double_asterisks(self):
        assert markdown_to_telegram_html("**резонанс (ringing)**") == "<b>резонанс (ringing)</b>"

    def test_bold_multiline_pairs(self):
        text = "• **Input Shaping** — инструмент\n• **PA (Pressure Advance)** — другое"
        assert "<b>Input Shaping</b>" in markdown_to_telegram_html(text)
        assert "<b>PA (Pressure Advance)</b>" in markdown_to_telegram_html(text)

    def test_italic_single_asterisk(self):
        assert markdown_to_telegram_html("*курсив* текст") == "<i>курсив</i> текст"

    def test_italic_underscore(self):
        assert markdown_to_telegram_html("и _вот так_ тоже") == "и <i>вот так</i> тоже"

    def test_snake_case_not_italicized(self):
        assert markdown_to_telegram_html("variable snake_case_word здесь") == (
            "variable snake_case_word здесь"
        )

    def test_inline_code(self):
        assert markdown_to_telegram_html("параметр `layer_height` в мм") == (
            "параметр <code>layer_height</code> в мм"
        )

    def test_code_block(self):
        text = "```python\nx = 1 < 2 & 3\n```"
        assert markdown_to_telegram_html(text) == "<pre>x = 1 &lt; 2 &amp; 3\n</pre>"

    def test_plain_bullets_untouched(self):
        text = "• пункт один\n• пункт два"
        assert markdown_to_telegram_html(text) == text


class TestAsteriskSafety:
    """Одиночные `*` и незакрытые пары не должны ломать отправку."""

    def test_unpaired_asterisk_kept(self):
        assert markdown_to_telegram_html("3 * 4 = 12") == "3 * 4 = 12"

    def test_single_asterisk_word_kept(self):
        assert markdown_to_telegram_html("это * звёздочка") == "это * звёздочка"

    def test_unclosed_bold_falls_back_to_plain(self):
        out = markdown_to_telegram_html("незакрытая **пара в тексте")
        assert "<b>" not in out
        assert "**" in out  # деградация к plain, а не потеря текста

    def test_no_tags_produced_from_plain_text(self):
        assert markdown_to_telegram_html("обычный текст без разметки") == (
            "обычный текст без разметки"
        )


class TestEscaping:
    def test_html_escaped(self):
        out = markdown_to_telegram_html("<b>жирный</b> & <i>наклонный</i>")
        assert out == "&lt;b&gt;жирный&lt;/b&gt; &amp; &lt;i&gt;наклонный&lt;/i&gt;"

    def test_url_ampersand_escaped(self):
        out = markdown_to_telegram_html("см https://wiki.anycubic.com/p?x=1&y=2")
        assert out == "см https://wiki.anycubic.com/p?x=1&amp;y=2"

    def test_url_underscores_not_italicized(self):
        out = markdown_to_telegram_html("https://wiki.anycubic.com/page_a_b")
        assert "<i>" not in out
        assert "page_a_b" in out

    def test_empty_string(self):
        assert markdown_to_telegram_html("") == ""


class TestMarkdownLinks:
    def test_link_converted(self):
        out = markdown_to_telegram_html("[вики](https://wiki.anycubic.com/kobra_s1)")
        assert out == '<a href="https://wiki.anycubic.com/kobra_s1">вики</a>'

    def test_link_label_escaped(self):
        out = markdown_to_telegram_html("[a<b](https://example.com)")
        assert out == '<a href="https://example.com">a&lt;b</a>'

    def test_broken_link_label_kept(self):
        # Не-URL в скобках ссылки не должен превратиться в href.
        out = markdown_to_telegram_html("[текст](не ссылка)")
        assert "<a " not in out
        assert "текст" in out


class TestTagsBalanced:
    def test_balanced(self):
        assert _tags_balanced("<b>x<i>y</i></b> ok")

    def test_unbalanced(self):
        assert not _tags_balanced("<b>x<i>y</b>")

    def test_unclosed(self):
        assert not _tags_balanced("<b>x")

    def test_self_closing(self):
        assert _tags_balanced("a<br/>b")

    def test_foreign_tags_not_generated_by_converter(self):
        # Конвертер экранирует весь HTML до генерации тегов, поэтому чужие
        # теги в выводе появиться не могут.
        out = markdown_to_telegram_html("<script>alert(1)</script>")
        assert "<script>" not in out
        assert "&lt;script&gt;" in out
