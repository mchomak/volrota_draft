import unittest

from legacy.volrota_vk_test_v3 import (
    build_result,
    clean_text,
    extract_hashtags,
    extract_media,
    extract_title,
    normalize_datetime,
    parse_post_id,
)


class VKParserDataTests(unittest.TestCase):
    def test_extracts_post_id_from_direct_or_query_post_url(self):
        self.assertEqual(parse_post_id("https://vk.ru/wall-158520732_22522"), "-158520732_22522")
        self.assertEqual(
            parse_post_id("https://vk.ru/volrota?w=wall-158520732_22522"),
            "-158520732_22522",
        )

    def test_normalizes_real_hover_date_with_comma_and_exact_time(self):
        self.assertEqual(
            normalize_datetime("1 ноя 2026, 13:01"),
            "2026-11-01T13:01:00",
        )

    def test_missing_year_or_time_is_not_guessed(self):
        self.assertIsNone(normalize_datetime("1 ноя"))

    def test_extracts_first_content_line_as_title(self):
        raw = "Заголовок новости\n\nОсновной текст.\n#Метка"
        self.assertEqual(extract_title(raw), "Заголовок новости")

    def test_cleans_text_without_collapsing_paragraphs(self):
        raw = "  Первая строка  \n\n\n Вторая строка \n"
        self.assertEqual(clean_text(raw), "Первая строка\n\nВторая строка")

    def test_extracts_all_hashtags_once_in_source_order(self):
        raw = "#ВолонтерскаяРота\n#СанктПетербург\n#ВолонтерскаяРота"
        self.assertEqual(
            extract_hashtags(raw), ["#ВолонтерскаяРота", "#СанктПетербург"]
        )

    def test_media_ids_keep_dom_order_and_drop_duplicate_representations(self):
        # Sanitized attribute values observed on the control post's video node.
        attrs_in_dom_order = [
            {"data-video": "-158520732_456243800"},
            {"href": "/video-158520732_456243800?list=[redacted]"},
        ]
        self.assertEqual(
            extract_media(attrs_in_dom_order),
            [
                {
                    "type": "video",
                    "owner_id": -158520732,
                    "media_id": 456243800,
                    "order": 1,
                }
            ],
        )

    def test_missing_fields_are_reported_without_fabricated_values(self):
        result = build_result(
            {
                "source": "https://vk.ru/wall-158520732_22522",
                "post_id": "-158520732_22522",
                "post_container_found": True,
                "text": "",
                "date_candidates": [],
                "media_attributes": [],
            }
        )
        self.assertIsNone(result["published_at"])
        self.assertIsNone(result["title"])
        self.assertEqual(result["text"], "")
        self.assertEqual(result["photos"], [])
        self.assertEqual(result["videos"], [])
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["errors"])

    def test_control_post_snapshot_builds_expected_structured_result(self):
        # Values came from the inspected post DOM; only the track token in the
        # video URL was omitted because it is not needed to identify the media.
        result = build_result(
            {
                "source": "https://vk.ru/wall-158520732_22522",
                "post_id": "-158520732_22522",
                "post_container_found": True,
                "text": (
                    "Активисты «Волонтерской Роты» и «Молодой Гвардии» Санкт-Петербурга "
                    "развернули гигантский Государственный флаг России в центре города\n\n"
                    "Напротив Законодательного собрания добровольцы развернули большой "
                    "российский флаг. Акция состоялась в рамках закрытия IV Санкт-Петербургского "
                    "межрегионального форума Всемирного русского народного собора "
                    "«Российское образование как фундамент единства народа».\n\n"
                    "Подробнее – смотрите в видео!\n\n#ВолонтерскаяРота\n#СанктПетербург"
                ),
                "date_candidates": ["1 ноя 2026, 13:01\n540 просмотров"],
                "hashtags": ["#ВолонтерскаяРота", "#СанктПетербург"],
                "media_attributes": [{"data-video": "-158520732_456243800"}],
            }
        )
        self.assertEqual(result["published_at"], "2026-11-01T13:01:00")
        self.assertIsNone(result["timezone"])
        self.assertEqual(result["videos"][0]["media_id"], 456243800)
        self.assertEqual(result["hashtags"], ["#ВолонтерскаяРота", "#СанктПетербург"])
        self.assertEqual(result["status"], "success")


if __name__ == "__main__":
    unittest.main()
