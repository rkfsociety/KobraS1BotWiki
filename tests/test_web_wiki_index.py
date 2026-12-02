from __future__ import annotations

import json
import threading
from contextlib import nullcontext

import pytest
import app.web_wiki_index as web_wiki_index

from app.web_wiki_index import (
    WebWikiIndex,
    WebWikiDoc,
    WebWikiIndexer,
    _extract_text_from_html,
    _fetch_docs,
    _looks_like_question,
    _looks_like_error_page,
    _load_cache,
    _extract_page_from_html,
    _normalize_wiki_url,
    _read_sitemap_urls,
    _save_cache,
)


def test_error_code_11404_title_is_not_mistaken_for_http_404():
    assert not _looks_like_error_page(
        "11404 Video stream startup failed | Anycubic Wiki",
        "Подробное описание ошибки запуска видеопотока." * 10,
    )


def test_http_404_title_is_still_detected_as_error_page():
    assert _looks_like_error_page("404 Not Found | Anycubic Wiki", "Страница не найдена.")


def test_looks_like_question_reuses_bounded_cache():
    text = "как настроить стол на kobra s1?"
    _looks_like_question.cache_clear()

    assert _looks_like_question(text)
    before = _looks_like_question.cache_info()
    assert _looks_like_question(text)
    after = _looks_like_question.cache_info()

    assert after.hits == before.hits + 1
    assert after.currsize == before.currsize


def test_indexer_normalizes_corrupted_state_without_refetching_valid_urls(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    cache_path = tmp_path / "cache.json"
    state_path.write_text(
        '{"cache_version": "2", "sitemap_url": 7, "base_url": null, '
        '"max_pages": -1, "urls": [" https://wiki.test/en/a ", 3], '
        '"next_idx": -4, "done_notified": "false"}',
        encoding="utf-8",
    )

    def fail_refetch(*_args, **_kwargs):
        raise AssertionError("valid cached URLs must not trigger sitemap fetch")

    monkeypatch.setattr("app.web_wiki_index._read_sitemap_urls", fail_refetch)
    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(),
        cache_path=str(cache_path),
        state_path=str(state_path),
        sitemap_url="https://wiki.test/sitemap.xml",
        base_url="https://wiki.test",
        max_pages=100,
    )

    assert "https://wiki.test/en/a" in indexer._state.urls
    assert indexer._state.next_idx == 0
    assert indexer._state.max_pages == 100
    assert indexer._state.done_notified is False


def test_indexer_does_not_refetch_urls_when_saved_configuration_is_stale(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        '{"cache_version": 2, "sitemap_url": "https://wiki.test/old.xml", '
        '"base_url": "https://wiki.test", "max_pages": 10, '
        '"urls": ["https://wiki.test/en/old"], "next_idx": 0}',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "app.web_wiki_index._read_sitemap_urls",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("startup must not fetch")),
    )
    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(),
        cache_path=str(tmp_path / "cache.json"),
        state_path=str(state_path),
        sitemap_url="https://wiki.test/new.xml",
        base_url="https://wiki.test",
        max_pages=20,
    )

    assert "https://wiki.test/en/old" in indexer._state.urls
    assert indexer._state.next_idx == 0


def test_indexer_caps_restored_urls_to_current_max_pages(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        '{"cache_version": 2, "sitemap_url": "https://wiki.test/sitemap.xml", '
        '"base_url": "https://wiki.test", "max_pages": 2, '
        '"urls": ["https://wiki.test/en/one", "https://wiki.test/en/two", '
        '"https://wiki.test/en/three"], "next_idx": 0}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "app.web_wiki_index._read_sitemap_urls",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must use cached state")),
    )

    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(),
        cache_path=str(tmp_path / "cache.json"),
        state_path=str(state_path),
        sitemap_url="https://wiki.test/sitemap.xml",
        base_url="https://wiki.test",
        max_pages=2,
    )

    assert indexer._state.urls[:2] == ["https://wiki.test/en/one", "https://wiki.test/en/two"]


def test_seed_marks_page_limit_when_local_snapshot_is_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(
        web_wiki_index,
        "_read_sitemap_snapshot_urls",
        lambda *_args, **_kwargs: [
            "https://wiki.test/en/a", "https://wiki.test/en/b", "https://wiki.test/en/c"
        ],
    )
    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(), cache_path=str(tmp_path / "cache.json"),
        state_path=str(tmp_path / "state.json"), sitemap_url="",
        base_url="https://wiki.test", max_pages=2, extra_urls=(),
    )

    assert indexer._state.limited is True
    assert indexer._state.dropped_urls >= 1


def test_extracts_wikijs_template_contents_instead_of_app_shell():
    title, text = _extract_text_from_html(
        """
        <html><head><title>Test page | Anycubic Wiki</title></head>
        <body><div id="root"><template slot="contents">
          <h1>Real article</h1><p>Replace the hotend carefully.</p>
        </template><nav>Navigation only</nav></div></body></html>
        """
    )

    assert title == "Test page | Anycubic Wiki"
    assert "real article" in text
    assert "replace the hotend carefully" in text
    assert "navigation only" not in text


def test_wiki_url_normalization_keeps_only_https_english_origin_urls():
    base = "https://wiki.test"
    assert _normalize_wiki_url("../en/setup?mode=1#top", base_url=base, source_url="https://wiki.test/en/home") == "https://wiki.test/en/setup"
    assert _normalize_wiki_url("https://outside.test/en/page", base_url=base) is None
    assert _normalize_wiki_url("http://wiki.test/en/page", base_url=base) is None
    assert _normalize_wiki_url("https://wiki.test/zh/page", base_url=base) is None


def test_page_parser_extracts_links_and_ignores_external_and_non_english_links():
    title, text, links = _extract_page_from_html(
        '<html><title>Setup</title><body><template slot="contents">'
        '<p>English content</p><a href="../nozzle#part">Nozzle</a>'
        '<a href="https://elsewhere.test/en/out">External</a>'
        '<a href="/ja/setup">Japanese</a></template></body></html>',
        "https://wiki.test/en/printer/home",
        "https://wiki.test",
    )
    assert title == "Setup"
    assert "english content" in text
    assert links == ["https://wiki.test/en/nozzle"]


def test_safe_http_get_rejects_external_redirect_before_following():
    requested = []

    class Response:
        status_code = 302
        headers = {"location": "https://outside.test/en/steal"}

    class Client:
        def stream(self, method, url, **kwargs):
            requested.append(url)
            return nullcontext(Response())

    with pytest.raises(ValueError, match="redirect"):
        web_wiki_index._safe_http_get(
            Client(), "https://wiki.test/en/page", base_url="https://wiki.test", max_bytes=100
        )
    assert requested == ["https://wiki.test/en/page"]


def test_upsert_docs_replaces_by_url_and_rebuilds_error_code_candidates():
    old = WebWikiDoc("Error 11518", "https://wiki.test/en/error-codes/11518-code", "old text")
    index = WebWikiIndex([old])
    updated = WebWikiDoc("Error 11518", old.url, "new text")
    index.upsert_docs([updated])
    assert index.doc_count == 1
    assert index.error_code_candidates("11518") == [updated]
    assert index.search("new text")[0][0] == updated


def test_legacy_cache_migrates_to_single_checkpoint_without_losing_documents(tmp_path):
    cache_path = tmp_path / "wiki.json"
    state_path = tmp_path / "state.json"
    old_doc = WebWikiDoc("Old", "https://wiki.test/en/old", "last good article")
    _save_cache(cache_path, [old_doc])
    state_path.write_text(
        '{"cache_version": 2, "urls": ["https://wiki.test/en/pending"], "next_idx": 0}',
        encoding="utf-8",
    )
    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(), cache_path=str(cache_path), state_path=str(state_path),
        sitemap_url="", base_url="https://wiki.test", max_pages=10,
    )
    indexer.load_cached_docs()
    indexer._save_state()

    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert payload["format"] == "anycubic-wiki-index"
    assert payload["documents"][0]["text"] == "last good article"
    assert "pending" in payload["state"]["urls"][0]
    assert cache_path.with_name("wiki.json.legacy").is_file()
    restored = WebWikiIndexer(
        index=WebWikiIndex.empty(), cache_path=str(cache_path), state_path=str(state_path),
        sitemap_url="", base_url="https://wiki.test", max_pages=10,
    )
    restored.load_cached_docs()
    assert restored.index.doc_count == 1


def test_failed_checkpoint_migration_keeps_legacy_cache_and_searchable_index(tmp_path, monkeypatch):
    cache_path = tmp_path / "wiki.json"
    state_path = tmp_path / "state.json"
    original = '[{"title":"Old","url":"https://wiki.test/en/old","text":"last good article"}]'
    cache_path.write_text(original, encoding="utf-8")
    index = WebWikiIndex.empty()
    indexer = WebWikiIndexer(
        index=index, cache_path=str(cache_path), state_path=str(state_path), sitemap_url="",
        base_url="https://wiki.test", max_pages=10,
    )
    indexer.load_cached_docs()
    monkeypatch.setattr(
        web_wiki_index, "_atomic_write_text", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full"))
    )

    with pytest.raises(OSError, match="disk full"):
        indexer._save_state()

    assert cache_path.read_text(encoding="utf-8") == original
    assert index.search("last good article")[0][0].url == "https://wiki.test/en/old"


def test_replace_docs_rebuilds_search_blobs():
    index = WebWikiIndex([WebWikiDoc(title="old", url="https://wiki.test/old", text="old")])
    index.replace_docs([WebWikiDoc(title="new", url="https://wiki.test/new", text="new")])

    assert index.doc_count == 1
    assert index.search("new")[0][0].url == "https://wiki.test/new"


def test_error_code_candidates_are_indexed_and_updated():
    first = WebWikiDoc(
        title="11518", url="https://wiki.test/en/error-codes/11518-code/s1", text="blockage"
    )
    index = WebWikiIndex([first])
    assert index.error_code_candidates("11518") == [first]
    assert index.error_code_candidates("11519") == []

    second = WebWikiDoc(
        title="11519", url="https://wiki.test/en/error-codes/11519-code", text="feeding"
    )
    index.add_docs([second])
    assert index.error_code_candidates("11519") == [second]

    replacement = WebWikiDoc(
        title="11520", url="https://wiki.test/en/error-codes/11520-code", text="sensor"
    )
    index.replace_docs([replacement])
    assert index.error_code_candidates("11518") == []
    assert index.error_code_candidates("11520") == [replacement]


def test_search_top_k_keeps_document_order_for_equal_scores():
    index = WebWikiIndex([
        WebWikiDoc(title="same", url="https://wiki.test/first", text="same"),
        WebWikiDoc(title="same", url="https://wiki.test/second", text="same"),
    ])

    assert [doc.url for doc, _ in index.search("same", top_k=2)] == [
        "https://wiki.test/first",
        "https://wiki.test/second",
    ]


def test_search_empty_query_returns_no_arbitrary_document():
    index = WebWikiIndex([
        WebWikiDoc(title="article", url="https://wiki.test/article", text="article"),
    ])

    assert index.search("   ") == []


def test_search_cache_hit_returns_copy():
    index = WebWikiIndex([
        WebWikiDoc(title="one", url="https://example.test/one", text="printer bed"),
        WebWikiDoc(title="two", url="https://example.test/two", text="printer nozzle"),
    ])

    first = index.search("printer", top_k=2)
    first.clear()

    assert [doc.title for doc, _ in index.search("printer", top_k=2)] == ["one", "two"]


def test_search_reuses_wider_cache_for_smaller_top_k(monkeypatch):
    index = WebWikiIndex([
        WebWikiDoc(title="one", url="https://example.test/one", text="printer bed"),
        WebWikiDoc(title="two", url="https://example.test/two", text="printer nozzle"),
    ])
    calls = 0
    original = index._score_one

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(index, "_score_one", counted)

    wide = index.search("printer", top_k=2)
    narrow = index.search("printer", top_k=1)

    assert calls == 2
    assert narrow == wide[:1]


def test_search_normalizes_equivalent_top_k_cache_keys():
    index = WebWikiIndex([
        WebWikiDoc(title="one", url="https://example.test/one", text="printer bed"),
    ])

    index.search("printer", top_k=0)
    index.search("printer", top_k=-1)

    assert len(index._search_cache) == 1


def test_index_cache_save_is_atomic(tmp_path):
    path = tmp_path / "nested" / "wiki.json"
    _save_cache(path, [WebWikiDoc(title="тест", url="https://example.test", text="текст")])

    assert '"title": "тест"' in path.read_text(encoding="utf-8")
    assert not list(path.parent.glob(".*.tmp"))


def test_load_cache_skips_corrupted_entries_and_keeps_valid_documents(tmp_path):
    path = tmp_path / "wiki.json"
    path.write_text(
        '[{"url": "https://wiki.test/a", "text": "valid article"}, '
        '"broken", {"url": "https://wiki.test/a", "text": "x"}, '
        '{"url": "https://wiki.test/b", "text": "second"}]',
        encoding="utf-8",
    )

    docs = _load_cache(path)

    assert [(doc.url, doc.text) for doc in docs] == [
        ("https://wiki.test/a", "valid article"),
        ("https://wiki.test/b", "second"),
    ]


def test_load_cache_rejects_oversized_file_before_json_decode(tmp_path, monkeypatch):
    path = tmp_path / "wiki.json"
    path.write_text("{}" * 20, encoding="utf-8")
    monkeypatch.setattr("app.web_wiki_index._MAX_INDEX_CACHE_BYTES", 10)

    assert _load_cache(path) == []


def test_search_does_not_cache_snapshot_completed_before_index_update(monkeypatch):
    index = WebWikiIndex([
        WebWikiDoc(title="same", url="https://wiki.test/old", text="same"),
    ])
    scoring_started = threading.Event()
    release_scoring = threading.Event()
    original_score_one = index._score_one

    def slow_score_one(*args):
        scoring_started.set()
        assert release_scoring.wait(timeout=2)
        return original_score_one(*args)

    monkeypatch.setattr(index, "_score_one", slow_score_one)
    worker = threading.Thread(target=index.search, args=("same",))
    worker.start()
    assert scoring_started.wait(timeout=2)

    index.replace_docs([
        WebWikiDoc(title="same", url="https://wiki.test/new", text="same"),
    ])
    release_scoring.set()
    worker.join(timeout=2)
    assert not worker.is_alive()

    assert index.search("same")[0][0].url == "https://wiki.test/new"


def test_add_docs_prepares_blobs_without_holding_index_lock(monkeypatch):
    index = WebWikiIndex([
        WebWikiDoc(title="old", url="https://wiki.test/old", text="printer bed"),
    ])
    preparing = threading.Event()
    release = threading.Event()
    original_make_blob = web_wiki_index._make_search_blob

    def slow_make_blob(doc):
        if doc.url.endswith("/new"):
            preparing.set()
            assert release.wait(timeout=2)
        return original_make_blob(doc)

    monkeypatch.setattr(web_wiki_index, "_make_search_blob", slow_make_blob)
    worker = threading.Thread(
        target=index.add_docs,
        args=([WebWikiDoc(title="new", url="https://wiki.test/new", text="printer nozzle")],),
    )
    worker.start()
    assert preparing.wait(timeout=2)

    # Если add_docs держит lock во время подготовки, этот поиск зависнет.
    assert index.search("printer", top_k=1)
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()


def test_sitemap_urls_are_deduplicated_and_extra_urls_are_added(monkeypatch):
    class Response:
        status_code = 200
        headers = {"content-type": "application/xml"}
        content = b"""
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://wiki.test/en/a</loc></url>
          <url><loc>https://wiki.test/en/a</loc></url>
          <url><loc>https://outside.test/en/no</loc></url>
        </urlset>
        """

        def iter_bytes(self):
            yield self.content

    clients = []

    class Client:
        def __init__(self, **kwargs):
            clients.append(self)
            self.closed = False

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.close()
            return False

        def stream(self, method, url, **kwargs):
            return nullcontext(Response())

    monkeypatch.setattr("app.web_wiki_index.httpx.Client", Client)

    urls = _read_sitemap_urls(
        "https://wiki.test/sitemap.xml",
        max_pages=10,
        base_url="https://wiki.test",
        extra_urls=("https://wiki.test/en/extra", "https://wiki.test/en/a"),
    )

    assert urls == ["https://wiki.test/en/extra", "https://wiki.test/en/a"]
    assert clients and clients[0].closed


def test_sitemap_rejects_oversized_response_before_xml_parse(monkeypatch):
    import app.web_wiki_index as wiki_index

    class Response:
        status_code = 200
        headers = {"content-type": "application/xml"}

        def iter_bytes(self):
            yield ("<urlset>" + ("x" * 100) + "</urlset>").encode()

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            return nullcontext(Response())

    monkeypatch.setattr(wiki_index.httpx, "Client", Client)
    monkeypatch.setattr(wiki_index, "_MAX_SITEMAP_BYTES", 10)

    with pytest.raises(ValueError, match="sitemap"):
        wiki_index._parse_sitemap_urls(
            "<urlset>" + ("x" * 100) + "</urlset>",
            max_pages=10,
            base_url="https://wiki.test",
        )


def test_sitemap_client_closes_and_uses_snapshot_when_request_fails(monkeypatch, tmp_path):
    clients = []

    class Client:
        def __init__(self, **kwargs):
            clients.append(self)
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.closed = True
            return False

        def stream(self, method, url, **kwargs):
            raise RuntimeError("network down")

    monkeypatch.setattr("app.web_wiki_index.httpx.Client", Client)
    snapshot_root = tmp_path
    (snapshot_root / "app").mkdir(parents=True)
    (snapshot_root / "data").mkdir()
    (snapshot_root / "data" / "sitemap.xml").write_text(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://wiki.test/en/home</loc></url></urlset>",
        encoding="utf-8",
    )
    monkeypatch.setattr("app.web_wiki_index.__file__", str(snapshot_root / "app" / "web_wiki_index.py"))

    urls = _read_sitemap_urls(
        "https://wiki.test/sitemap.xml",
        max_pages=10,
        base_url="https://wiki.test",
    )

    assert clients and clients[0].closed
    assert urls == ["https://wiki.test/en/home"]


def test_fetch_docs_client_closes_when_request_fails(monkeypatch):
    clients = []

    class Client:
        def __init__(self, **kwargs):
            clients.append(self)
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.closed = True
            return False

        def stream(self, method, url, **kwargs):
            raise KeyboardInterrupt

    monkeypatch.setattr("app.web_wiki_index.httpx.Client", Client)

    with pytest.raises(RuntimeError, match="скачать страницы"):
        _fetch_docs(["https://wiki.test/page"])

    assert clients and clients[0].closed


def test_fetch_docs_skips_oversized_page_before_html_parse(monkeypatch):
    import app.web_wiki_index as wiki_index

    class Response:
        status_code = 200
        headers = {"content-type": "text/html"}

        def iter_bytes(self):
            yield ("<html>" + ("x" * 100) + "</html>").encode()

    class Client:
        def __init__(self, **kwargs):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True
            return False

        def stream(self, method, url, **kwargs):
            return nullcontext(Response())

    monkeypatch.setattr(wiki_index.httpx, "Client", Client)
    monkeypatch.setattr(wiki_index, "_MAX_WIKI_PAGE_BYTES", 10)

    with pytest.raises(RuntimeError, match="скачать страницы"):
        _fetch_docs(["https://wiki.test/page"])


def test_status_snapshot_logs_info_only_on_status_change(caplog):
    """Повторные снапшоты шага индексера не должны спамить лог-зеркало (INFO)."""
    import logging as _logging

    state = web_wiki_index.WikiState(
        sitemap_url="https://wiki.test/sitemap.xml",
        base_url="https://wiki.test",
        max_pages=10,
        urls=[],
        status="running",
    )
    indexer = WebWikiIndexer(
        index=WebWikiIndex.empty(),
        cache_path="unused-cache.json",
        state_path="unused-state.json",
        sitemap_url="https://wiki.test/sitemap.xml",
        base_url="https://wiki.test",
        max_pages=10,
    )

    with caplog.at_level(_logging.DEBUG):
        indexer._log_status_snapshot(state, queue=5, docs=100, updated=3)
        indexer._log_status_snapshot(state, queue=4, docs=101, updated=1)
        indexer._log_status_snapshot(state, queue=4, docs=101, updated=0)
        state.status = "waiting-retry"
        indexer._log_status_snapshot(state, queue=1, docs=101, updated=0)
        indexer._log_status_snapshot(state, queue=1, docs=101, updated=0)

    infos = [
        r.getMessage() for r in caplog.records
        if r.levelno == _logging.INFO and r.getMessage().startswith("Индексация вики:")
    ]
    debugs = [
        r.getMessage() for r in caplog.records
        if r.levelno == _logging.DEBUG and r.getMessage().startswith("Индексация вики:")
    ]

    # INFO — только первая строка статуса и смена статуса; повторы — DEBUG.
    assert len(infos) == 2
    assert "status=running" in infos[0]
    assert "status=waiting-retry" in infos[1]
    assert len(debugs) == 3
