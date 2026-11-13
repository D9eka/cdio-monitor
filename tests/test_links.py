import pytest

from monitor.links import classify, extract_urls


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://disk.yandex.ru/d/AbCdEf123", "yadisk"),
        ("https://disk.yandex.com/i/xyz", "yadisk"),
        ("https://yadi.sk/d/old-link", "yadisk"),
        ("https://disk.360.yandex.ru/d/abc", "yadisk"),
        ("https://elearn.urfu.ru/course/view.php?id=1234", "elearn"),
        ("https://bbb.urfu.ru/playback/presentation/2.3/abc-123", "bbb"),
        ("https://bbb3.example.org/b/ivan-xyz", "bbb"),
        ("https://meet.example.com/playback/presentation/2.0/x", "bbb"),
        ("https://urfu.ktalk.ru/abcd1234", "tolk"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "video"),
        ("https://youtu.be/dQw4w9WgXcQ", "video"),
        ("https://rutube.ru/video/abc/", "video"),
        ("https://vk.com/video-123_456", "video"),
        ("https://vkvideo.ru/video-1_2", "video"),
        ("https://files.example.org/lecture-3.mp4", "video"),
        ("https://vk.com/club123", "other"),
        ("https://urfu.ru/ru/students/", "other"),
        ("https://notyandex.ru/disk.yandex.ru", "other"),
    ],
)
def test_classify(url, kind):
    assert classify(url) == kind


def test_trailing_punctuation_and_brackets():
    text = "Материалы: https://disk.yandex.ru/d/Abc. Запись (https://bbb.urfu.ru/playback/presentation/2.3/x), а ещё https://ru.wikipedia.org/wiki/V-Model_(software)!"
    assert extract_urls(text) == [
        "https://disk.yandex.ru/d/Abc",
        "https://bbb.urfu.ru/playback/presentation/2.3/x",
        "https://ru.wikipedia.org/wiki/V-Model_(software)",
    ]


def test_bare_known_domains_and_www():
    text = "лежит на disk.yandex.ru/d/xyz и www.youtube.com/watch?v=1"
    assert extract_urls(text) == ["https://disk.yandex.ru/d/xyz", "https://www.youtube.com/watch?v=1"]


def test_unknown_bare_domain_is_ignored():
    assert extract_urls("пишите на example.ru/form или в чат") == []


def test_duplicates_and_extra_keep_order():
    text = "https://a.ru/1 и снова https://a.ru/1, потом https://b.ru/2"
    urls = extract_urls(text, extra=["https://elearn.urfu.ru/x", "https://b.ru/2"])
    assert urls == ["https://a.ru/1", "https://b.ru/2", "https://elearn.urfu.ru/x"]


def test_cyrillic_text_around_and_guillemets():
    assert extract_urls("Ссылка «https://disk.yandex.ru/d/Q1»—смотрите") == ["https://disk.yandex.ru/d/Q1"]


def test_empty():
    assert extract_urls(None) == []
    assert extract_urls("") == []


def test_breadcrumb_arrow_ends_url():
    # «›» из хлебных крошек поисковика не часть адреса
    assert extract_urls("mizgulin.beget.tech › https://mizgulin.beget.tech›2024/lab") == ["https://mizgulin.beget.tech"]
