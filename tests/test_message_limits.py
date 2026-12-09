"""Bounded Telegram presentation with intact links and Unicode text."""

from dataclasses import asdict
from html.parser import HTMLParser
import unittest
from unittest.mock import Mock

from models import Job
import telegram_sender as tg


def utf16_units(text):
    # Independent of the formatter's implementation; astral emoji use two units.
    return len(text.encode("utf-16-le")) // 2


class MessageHTML(HTMLParser):
    def __init__(self, message):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.links = []
        self.stack = []
        self.feed(message)
        self.close()
        if self.stack:
            raise AssertionError("Unclosed HTML tags")

    def handle_starttag(self, tag, attrs):
        if tag not in {"a", "b"}:
            raise AssertionError(f"Unexpected HTML tag: {tag}")
        self.stack.append(tag)
        if tag == "a":
            self.links.append(dict(attrs)["href"])

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise AssertionError(f"Unbalanced HTML tag: {tag}")

    def handle_data(self, data):
        self.text.append(data)


class TelegramMessageLimitTests(unittest.TestCase):
    def job(self, **fields):
        values = {
            "title": "Backend Developer", "company": "Acme & Co", "location": "Cairo, Egypt",
            "url": "https://example.test/apply?x=1&y=2", "source": "wuzzuf",
            "salary": "EGP 30,000", "job_type": "Full time",
        }
        values.update(fields)
        return Job(**values)

    def test_ordinary_message_is_unchanged(self):
        self.assertEqual(tg.format_job_message(self.job()), '\n'.join([
            '⚙️ <b>Backend Developer</b>', '🏢 Acme &amp; Co', '📍 Cairo, Egypt',
            '💰 EGP 30,000', '📋 Full time', '',
            '🔗 <a href="https://example.test/apply?x=1&amp;y=2">Apply Now</a>',
            '📡 Source: WUZZUF', '#Egypt',
        ]))

    def test_long_fields_remain_readable_balanced_and_keep_the_application_url(self):
        for field in ("title", "company", "location", "salary", "job_type", "original_source"):
            for text in ("long value " * 1000, "مهندس برمجيات " * 1000, "😀" * 3000, "& <tag> \"نص\" " * 1000):
                with self.subTest(field=field, text=text[:20]):
                    job = self.job(**{field: text})
                    original = asdict(job)
                    message = tg.format_job_message(job)
                    parsed = MessageHTML(message)
                    self.assertLessEqual(utf16_units(''.join(parsed.text)), 4000)
                    self.assertEqual(parsed.links, [job.url])
                    self.assertIn("Apply Now", message)
                    self.assertIn("…", message)
                    self.assertEqual(asdict(job), original, "Presentation must not truncate stored job fields")

    def test_combined_long_fields_keep_official_provenance_and_eligibility(self):
        job = self.job(
            title="مهندس 😀 " * 1000, company="شركة & شركاء " * 1000,
            location="Riyadh, Saudi Arabia " * 1000, salary="راتب 💵 " * 1000,
            job_type="Full time " * 1000, original_source="Employer & Careers " * 1000,
            source="linkedin", apply_source_key="ats_greenhouse", eligibility="SAUDI_ONLY",
        )
        message = tg.format_job_message(job)
        parsed = MessageHTML(message)
        self.assertLessEqual(utf16_units(''.join(parsed.text)), 4000)
        self.assertEqual(parsed.links, [job.url])
        self.assertIn("Apply on official careers", message)
        self.assertIn("Eligibility: Saudi nationals only (stated)", message)
        self.assertIn("Discovered via:", message)
        self.assertIn("(official)", message)

    def test_plain_fallback_measures_utf16_instead_of_python_characters(self):
        fallback = tg._plain_text_fallback("😀" * 3000)
        self.assertLessEqual(utf16_units(fallback), 4000)
        self.assertTrue(fallback.endswith("…"))
        self.assertNotIn("\ufffd", fallback)

    def test_long_plain_fallback_preserves_decoded_full_links(self):
        url = "https://example.test/apply?x=1&y=2"
        message = '<b>' + 'مهندس 😀 &amp; ' * 1000 + '</b>\n🔗 <a href="https://example.test/apply?x=1&amp;y=2">Apply Now</a>'
        fallback = tg._plain_text_fallback(message)
        self.assertLessEqual(utf16_units(fallback), 4000)
        self.assertIn("Apply Now: " + url, fallback)
        self.assertIn("مهندس", fallback)
        self.assertNotIn("&amp;", fallback)
        self.assertNotIn("<b>", fallback)

    def test_large_application_url_gets_space_before_metadata(self):
        url = "https://example.test/apply?token=" + "x" * 3600
        job = self.job(title="Developer " * 1000, company="Company " * 1000, salary="Salary " * 1000, url=url)
        fallback = tg._plain_text_fallback(tg.format_job_message(job))
        self.assertLessEqual(utf16_units(fallback), 4000)
        self.assertIn("Apply Now: " + url, fallback)

    def test_small_fallback_preserves_existing_output(self):
        message = '<b>A &amp; B</b> <a href="https://example.test/?x=1&amp;y=2">Apply</a>'
        self.assertEqual(tg._plain_text_fallback(message), "A & B Apply: https://example.test/?x=1&y=2")

    def client(self, responses):
        session = Mock()
        session.post.side_effect = responses
        client = tg.TelegramClient(
            bot_token="fixture", group_id="fixture", session=session,
            limiter=tg.TelegramRateLimiter(0), max_inline_retries=0,
        )
        return client, session

    def response(self, status, description=""):
        response = Mock(status_code=status, text=description)
        response.json.return_value = {"ok": status == 200, "description": description, "result": {"message_id": 7}}
        return response

    def test_mocked_error_fallback_sends_bounded_text_with_the_original_apply_url(self):
        for error in ("Bad Request: can't parse entities", "Bad Request: message is too long"):
            with self.subTest(error=error):
                job = self.job(title="مهندس 😀 " * 1000, company="شركة & شركاء " * 1000, salary="💵 " * 1000)
                client, session = self.client([self.response(400, error), self.response(200)])
                result = client.send_message(tg.format_job_message(job), 10)
                self.assertTrue(result.success)
                self.assertTrue(result.fallback_used)
                self.assertEqual(session.post.call_count, 2)
                first, second = [call.kwargs["json"] for call in session.post.call_args_list]
                self.assertLessEqual(utf16_units(''.join(MessageHTML(first["text"]).text)), 4000)
                self.assertNotIn("parse_mode", second)
                self.assertEqual(second["message_thread_id"], 10)
                self.assertLessEqual(utf16_units(second["text"]), 4000)
                self.assertIn(job.url, second["text"])

    def test_fallback_does_not_send_a_damaged_url_when_the_url_alone_cannot_fit(self):
        job = self.job(url="https://example.test/apply?token=" + "x" * 4000)
        client, session = self.client([self.response(400, "Bad Request: can't parse entities")])
        result = client.send_message(tg.format_job_message(job))
        self.assertEqual(result.outcome, tg.NON_RETRYABLE)
        self.assertFalse(result.fallback_used)
        self.assertEqual(session.post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
