import subprocess
import sys
from types import SimpleNamespace

from retrieval import lexical_analyzer
from retrieval.lexical_analyzer import (
    extract_namespace_wildcards,
    extract_qualified_identifiers,
    code_tokens,
    cjk_tokens,
    content_tokens,
    fts_query,
    has_qualified_identifier,
    identifier_phrase_fts_query,
    identifier_phrase_tokens,
    identifier_phrases,
    is_safe_compact_qualified_identifier,
    parse_qualified_identifier,
    parse_namespace_wildcard,
    qualified_code_fts_query,
)


def test_dual_channel_tokens_split_code_names_and_keep_cjk_ngrams() -> None:
    assert {"httpserver", "http", "server", "get_record", "get", "record", "foo-bar", "bar", "foo/bar"} <= set(
        code_tokens("HTTPServer get_record foo-bar foo/bar")
    )
    assert {"知识", "识库", "库检", "检索"} <= set(cjk_tokens("知识库检索"))
    assert {"oauth2", "oauth", "2"} <= set(code_tokens("OAuth2"))
    assert {"ui/serverwidget", "serverwidget"} <= set(code_tokens("N/ui/serverWidget"))
    assert "nquery" in code_tokens("N/query")


def test_cjk_tokens_use_optional_jieba_and_keep_bigram_fallback(monkeypatch) -> None:
    monkeypatch.setattr(
        lexical_analyzer,
        "_jieba",
        SimpleNamespace(cut_for_search=lambda text: ["人工智能", "智能", "Search"]),
    )

    assert {"人工智能", "智能", "人工", "工智", "智能"} <= set(cjk_tokens("人工智能Search"))
    assert "search" not in cjk_tokens("人工智能Search")


def test_cjk_tokens_fall_back_to_deterministic_bigrams_without_jieba(monkeypatch) -> None:
    monkeypatch.setattr(lexical_analyzer, "_jieba", None)

    assert cjk_tokens("知识库检索") == ["知识", "识库", "库检", "检索"]


def test_jieba_is_not_loaded_for_module_import_or_latin_only_text() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "\n".join((
            "import sys",
            "import retrieval.lexical_analyzer as la",
            "assert 'jieba' not in sys.modules",
            "la.cjk_tokens('hello world')",
            "la.content_tokens('HTTPServer OAuth2 N/record')",
            "assert 'jieba' not in sys.modules",
        ))],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    assert result.stderr == ""


def test_jieba_initialization_and_cjk_calls_are_silent() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "\n".join((
            "from retrieval.lexical_analyzer import cjk_tokens, warmup",
            "cjk_tokens('知识库检索')",
            "warmup()",
        ))],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    assert "Building prefix dict" not in result.stderr
    assert "Loading model" not in result.stderr


def test_first_cjk_calls_silence_and_initialize_jieba_once_without_warmup() -> None:
    script = "\n".join((
        "import sys, warnings",
        "from retrieval import lexical_analyzer as la",
        "import jieba",
        "initializations = 0",
        "original_initialize = jieba.initialize",
        "def noisy_initialize():",
        "    global initializations",
        "    initializations += 1",
        "    print('INITIALIZATION_STDOUT')",
        "    warnings.warn('pkg_resources initialization warning', UserWarning)",
        "    original_initialize()",
        "jieba.initialize = noisy_initialize",
        "la._jieba = jieba",
        "first, second = sys.argv[1:]",
        "getattr(la, first)('知识库检索')",
        "getattr(la, second)('知识库检索')",
        "assert initializations == 1, initializations",
    ))
    for first, second in (("cjk_tokens", "content_tokens"), ("content_tokens", "cjk_tokens")):
        result = subprocess.run(
            [sys.executable, "-c", script, first, second],
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout == ""
        assert result.stderr == ""


def test_concurrent_cjk_calls_do_not_replace_process_stdout() -> None:
    script = "\n".join((
        "import sys",
        "from concurrent.futures import ThreadPoolExecutor",
        "from retrieval.lexical_analyzer import cjk_tokens",
        "original_stdout = sys.stdout",
        "with ThreadPoolExecutor(max_workers=8) as pool:",
        "    results = list(pool.map(cjk_tokens, ['知识库检索'] * 64))",
        "assert all(results)",
        "assert sys.stdout is original_stdout",
    ))
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    assert result.stderr == ""


def test_content_tokens_remove_query_stopwords_and_fall_back_for_empty_content() -> None:
    terms = content_tokens("这方面是否存在没有记录过的设置呢？ How does MQTT QoS work?")
    assert {"方面", "记录", "设置", "mqtt", "qos", "work"} <= set(terms)
    assert "does" not in terms and "how" not in terms
    assert content_tokens("的了是") == cjk_tokens("的了是")


def test_content_tokens_keep_separate_language_channels() -> None:
    terms = set(content_tokens("MCP 查询接口 schema"))
    assert {"mcp", "schema", "查询", "接口"} <= terms


def test_content_tokens_keep_cjk_terms_and_latin_identifiers_independently() -> None:
    terms = set(content_tokens("runtime 上下文 API 错误处理"))
    assert {"runtime", "api", "上下文", "错误处理", "错误", "处理"} <= terms


def test_content_tokens_do_not_double_count_mapped_or_qualified_terms() -> None:
    qualified = set(content_tokens("TBA/OAuth 页"))
    assert {"tba", "oauth"} <= qualified
    assert not {"tba/oauth", "tbaoauth"} & qualified

    translated = set(content_tokens("page-storage 契约"))
    assert {"page", "storage", "契约"} <= translated
    assert "contract" not in translated

    for identifier, atoms in (("OAuth2", {"oauth", "2"}),
                              ("getCurrentScript", {"get", "current", "script"})):
        terms = set(content_tokens(identifier))
        assert atoms <= terms
        assert identifier.casefold() not in terms

    camel_terms = set(content_tokens("WiFi QoS RESTlet"))
    assert {"wifi", "qos", "restlet"} <= camel_terms
    assert not {"wi", "fi", "qo", "s", "res", "tlet"} & camel_terms


def test_content_tokens_do_not_translate_cjk_terms() -> None:
    terms = set(content_tokens("Workflow Action 脚本和原生工作流动作差别？"))

    assert {"workflow", "action", "脚本", "原生", "差别"} <= terms
    assert not {"script", "native", "difference", "compare"} & terms


def test_content_tokens_preserve_compounds_and_only_remove_standalone_cjk_stopwords() -> None:
    for phrase in ("配置中心", "优先级", "对称加密", "有效"):
        assert content_tokens(phrase)
    assert "是" not in content_tokens("配置中心 是 优先级")
    for phrase in ("那个", "上周", "以后", "一直", "应该", "哪个", "先"):
        assert content_tokens(phrase) == lexical_analyzer.tokens(phrase)


def test_qualified_code_fts_query_keeps_parsed_segments_and_verbatim_phrase() -> None:
    query = qualified_code_fts_query("N/record")
    assert '"n" AND "record"' in query
    assert '"n record"' in query


def test_qualified_code_fts_query_preserves_list_record_as_a_phrase() -> None:
    query = qualified_code_fts_query("List/Record")
    assert '"list" AND "record"' in query
    assert '"list record"' in query


def test_qualified_code_fts_query_or_combines_multiple_matches() -> None:
    query = qualified_code_fts_query("N/record and N/search")
    assert '"n" AND "record"' in query
    assert '"n record"' in query
    assert '"n search"' in query


def test_qualified_code_ignores_single_letter_stopwords_in_prose() -> None:
    assert qualified_code_fts_query("I find the Service Ledger details") == ""


def test_identifier_phrase_fts_query_strict_and_over_latin_tokens() -> None:
    query = identifier_phrase_fts_query("配置netsuite系统内ai connector的mcp工具的完整步骤是什么")
    assert query == '"netsuite" AND "ai" AND "connector" AND "mcp"'


def test_identifier_phrase_fts_query_requires_a_multiword_english_run() -> None:
    assert identifier_phrase_fts_query("自定义 List/Record 字段关联 Subsidiary 标准记录 typeId 是多少") == ""
    assert identifier_phrase_fts_query("N/record模块有哪些方法？") == ""
    assert identifier_phrase_fts_query("纯中文问题") == ""


def test_identifier_phrase_tokens_drop_single_letter_namespace_segments() -> None:
    assert identifier_phrase_tokens("N/record module methods") == ["record", "module", "methods"]


def test_identifier_phrases_extract_only_space_separated_runs() -> None:
    assert identifier_phrases("配置netsuite系统内ai connector的mcp工具的完整步骤") == ["ai connector"]
    assert identifier_phrases("自定义 List/Record 字段关联 Subsidiary 标准记录 typeId 是多少") == []


def test_qualified_identifier_aliases_share_one_canonical_id() -> None:
    forms = ("N/auth", "N auth", "Nauth", "N-auth", "N_auth", "n/AUTH")
    parsed = [parse_qualified_identifier(form) for form in forms]

    assert {item.canonical_id for item in parsed} == {"n/auth"}
    assert {"N/auth", "N auth", "Nauth", "N-auth", "N_auth"} <= set(parsed[0].aliases)


def test_qualified_identifier_parser_is_not_net_suite_specific() -> None:
    assert parse_qualified_identifier("Foo/Bar").canonical_id == "foo/bar"
    assert parse_qualified_identifier("FooBar").canonical_id == "foo/bar"
    query = qualified_code_fts_query("Foo/Bar and Baz/qux")
    assert '"foo" AND "bar"' in query
    assert '"baz" AND "qux"' in query


def test_namespace_wildcard_is_discovery_intent_and_not_a_prefix_fts_term() -> None:
    wildcard = parse_namespace_wildcard("N / *")

    assert wildcard.canonical_prefix == "n"
    assert extract_namespace_wildcards("n/* and Foo / *") == [
        parse_namespace_wildcard("n/*"),
        parse_namespace_wildcard("Foo / *"),
    ]
    assert '"n"' not in fts_query("N/* modules")


def test_automatic_compact_extraction_rejects_net_suite_but_keeps_nauth() -> None:
    assert [item.canonical_id for item in extract_qualified_identifiers("LinkedIn") ] == []
    assert qualified_code_fts_query("LinkedIn") == ""
    assert has_qualified_identifier("LinkedIn") is False
    assert [item.canonical_id for item in extract_qualified_identifiers("Nauth") ] == ["n/auth"]
    assert '"n" AND "auth"' in qualified_code_fts_query("Nauth")
    assert is_safe_compact_qualified_identifier("issueinventorynumber") is False
    assert is_safe_compact_qualified_identifier("Nauth") is True
    assert '"i" AND "ssueinventorynumber"' not in qualified_code_fts_query("issueinventorynumber")
    assert extract_qualified_identifiers("Suitelet script") == []


def test_qualified_identifier_supports_nested_slash_segments() -> None:
    parsed = parse_qualified_identifier("N/crypto/certificate")

    assert parsed.canonical_id == "n/crypto/certificate"
    assert parsed.name_segments == ("crypto", "certificate")
    assert [item.canonical_id for item in extract_qualified_identifiers("N/ui/serverWidget") ] == [
        "n/ui/serverwidget"
    ]
    query = qualified_code_fts_query("N/crypto/certificate")
    assert '"n" AND "crypto" AND "certificate"' in query
    assert '"n crypto certificate"' in query
