"""Unit tests for AIRozana content research, grounding, retry, Gemini fallback, and Telegram approval."""
import base64
import io
import os
import sys
import tempfile
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "airozana"))
import bot  # noqa: E402


def _make_story(idx, title, link, source="TechCrunch AI", summary=None, tier=2, direct_url=True):
    return {
        "title": title,
        "link": link,
        "source": source,
        "pub_date": "Mon, 28 Dec 2026 08:00:00 GMT",
        "summary": summary
        if summary is not None
        else (
            f"{source} reports verified technical details about {title}. "
            "The update is rolling out gradually with documentation on the official page."
        ),
        "tier": tier,
        "direct_url": direct_url,
    }


def _http_err(url, code, body=b'{"error":{}}'):
    err = urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(body))
    wrapped = RuntimeError(f"HTTP {code}")
    wrapped.__cause__ = err
    return wrapped


class AIRozanaTests(unittest.TestCase):
    def test_1_rejects_fabricated_product_version_deterministically(self):
        story = _make_story(
            0,
            "Apple updates Siri summarization controls",
            "https://techcrunch.com/apple-siri-update",
            summary="Apple shared updated summarization controls for Siri in its latest beta notes without mentioning a new major version.",
        )
        draft = {
            "index": 0,
            "topic": "Apple Siri update",
            "title": "iOS 27.3 brings crazy new Siri AI!",
            "caption": "Apple launched iOS 27.3 today.",
            "scenes": [
                "Dosto iOS 27.3 aa gaya hai.",
                "Isme naye Siri controls milte hain.",
            ],
        }
        with patch.object(bot, "ask") as mock_ask:
            ok, reason, claims = bot.review_script(story, story["summary"], draft, "2026-12-28")
        self.assertFalse(ok)
        self.assertIn("iOS 27.3", reason)
        self.assertTrue(any("iOS 27.3" in c for c in claims))
        mock_ask.assert_not_called()

    def test_2_rejects_unsupported_feature_announcement(self):
        story = _make_story(
            0,
            "Meta updates WhatsApp privacy settings page",
            "https://www.theverge.com/whatsapp-privacy",
            source="The Verge AI",
            summary="Meta refreshed the layout of WhatsApp's existing privacy settings menu to make group controls easier to find.",
        )
        draft = {
            "index": 0,
            "topic": "WhatsApp AI incognito mode",
            "title": "Meta launched WhatsApp Incognito Mode for AI chats!",
            "caption": "Meta rolled out an incognito mode for AI chats on WhatsApp.",
            "scenes": ["Meta ne WhatsApp incognito AI mode launch kar diya hai."],
        }
        reviewer_reply = {
            "ok": False,
            "reason": "Source only describes a privacy menu layout update; WhatsApp incognito mode for AI chats is unsupported.",
            "rejected_claims": ["Meta launched WhatsApp incognito mode for AI chats"],
        }
        with patch.object(bot, "ask", return_value=reviewer_reply):
            ok, reason, claims = bot.review_script(story, story["summary"], draft, "2026-12-28")
        self.assertFalse(ok)
        self.assertIn("incognito", reason.lower())
        self.assertEqual(claims, ["Meta launched WhatsApp incognito mode for AI chats"])

    def test_3_selects_different_story_after_rejection_max_three_attempts(self):
        stories = [
            _make_story(i, f"Distinct AI Story {i}", f"https://example.com/story-{i}")
            for i in range(5)
        ]
        drafted_urls = []

        def fake_ask(prompt):
            if "DRAFT SCRIPT TO CHECK" in prompt:
                return {"ok": False, "reason": "Unsupported claim", "rejected_claims": ["claim X"]}
            # Record which story URL the writer prompt received.
            for st in stories:
                if st["link"] in prompt:
                    drafted_urls.append(st["link"])
                    return {
                        "skip": False,
                        "index": 0,
                        "topic": f"Topic for {st['title']}",
                        "title": st["title"],
                        "caption": "Source-backed summary.",
                        "scenes": ["Scene 1.", "Scene 2."],
                    }
            raise AssertionError("Prompt did not include story URL")

        with patch.object(bot, "gather_story_evidence", side_effect=lambda s: s["summary"]), \
             patch.object(bot, "ask", side_effect=fake_ask):
            with self.assertRaises(bot.ScriptRejectedError) as ctx:
                bot.make_script(stories, [])

        self.assertEqual(len(drafted_urls), 3)
        self.assertEqual(len(set(drafted_urls)), 3, "Must never retry the same rejected story")
        self.assertIn("All 3 distinct story attempt(s) were rejected", str(ctx.exception))

    def test_4_succeeds_after_earlier_rejection_on_different_story(self):
        stories = [
            _make_story(0, "Bad Story With Fake Version", "https://example.com/bad"),
            _make_story(1, "Google launches updated Gemini developer tool", "https://blog.google/gemini-dev", source="Google AI Blog"),
        ]
        seen_urls = []

        def fake_ask(prompt):
            if "DRAFT SCRIPT TO CHECK" in prompt:
                return {"ok": True, "reason": "All claims match source.", "rejected_claims": []}
            if "https://example.com/bad" in prompt:
                seen_urls.append("https://example.com/bad")
                return {
                    "skip": False,
                    "index": 0,
                    "topic": "Bad Story",
                    "title": "Fake iOS 27.3 launch",
                    "caption": "Mentions iOS 27.3 which is not in source.",
                    "scenes": ["iOS 27.3 aa gaya."],
                }
            if "https://blog.google/gemini-dev" in prompt:
                seen_urls.append("https://blog.google/gemini-dev")
                return {
                    "skip": False,
                    "index": 1,
                    "topic": "Google Gemini developer tool update",
                    "title": "Google updates Gemini developer tool",
                    "caption": "Google AI Blog ke mutabik developer tool mein update aaya hai.",
                    "scenes": ["Google AI Blog ke mutabik naya update aaya hai."],
                }
            raise AssertionError("Unexpected prompt")

        with patch.object(bot, "gather_story_evidence", side_effect=lambda s: s["summary"]), \
             patch.object(bot, "ask", side_effect=fake_ask):
            result = bot.make_script(stories, [])

        self.assertEqual(seen_urls, ["https://example.com/bad", "https://blog.google/gemini-dev"])
        self.assertEqual(result["index"], 1)
        self.assertEqual(result["topic"], "Google Gemini developer tool update")

    def test_5_telegram_alert_when_all_attempts_fail(self):
        err_rejected = bot.ScriptRejectedError("All 3 distinct story attempt(s) were rejected: Story A: fake claim")
        alert_rej = bot.format_failure_alert(err_rejected)
        self.assertIn("No verified script approved", alert_rej)
        self.assertIn("No post was published", alert_rej)

        err_gemini = bot.GeminiUnavailableError("All Gemini models failed (gemini-3.8-flash, gemini-3.5-flash-lite)")
        alert_gem = bot.format_failure_alert(err_gemini)
        self.assertIn("Gemini temporarily unavailable", alert_gem)
        self.assertIn("No post was published", alert_gem)

    def test_6_gemini_primary_failure_and_fallback_success_and_permanent_errors(self):
        for code in (429, 500, 502, 503, 504):
            calls = []
            sleeps = []

            def fake_post(url, body, headers=None, label=None, timeout=45):
                calls.append((label, timeout))
                if "gemini-3.8-flash" in url:
                    raise _http_err(url, code)
                return {"candidates": [{"content": {"parts": [
                    {"thought": True, "text": "thinking..."},
                    {"text": '{"ok": true}'},
                ]}}]}

            with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}, clear=True), \
                 patch.object(bot, "post_json", side_effect=fake_post), \
                 patch("time.sleep", side_effect=sleeps.append):
                self.assertEqual(bot.ask("test"), {"ok": True})

            self.assertEqual([c[0] for c in calls], [
                "Gemini (gemini-3.8-flash)",
                "Gemini (gemini-3.8-flash)",
                "Gemini (gemini-3.8-flash)",
                "Gemini (gemini-3.5-flash-lite)",
            ])
            self.assertTrue(all(c[1] == bot.GEMINI_TEXT_TIMEOUT for c in calls))
            self.assertEqual(len(sleeps), 2)
            self.assertTrue(2.25 <= sleeps[0] <= 3.75)
            self.assertTrue(4.5 <= sleeps[1] <= 7.5)

        for perm_code in (400, 401, 403, 404):
            calls = []

            def fake_perm(url, body, headers=None, label=None, timeout=45):
                calls.append(label)
                raise _http_err(url, perm_code)

            with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}, clear=True), \
                 patch.object(bot, "post_json", side_effect=fake_perm), \
                 patch("time.sleep"):
                with self.assertRaises(RuntimeError) as ctx:
                    bot.ask("test")
                self.assertNotIsInstance(ctx.exception, bot.GeminiUnavailableError)
            self.assertEqual(calls, ["Gemini (gemini-3.8-flash)"])

    def test_7_video_caption_approval_and_history_dedupe(self):
        # Audio WAV (Gemini 3.8 TTS default) + raw PCM (legacy)
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "g38.wav"
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x00\x00" * 12000)
            wav_bytes = buf.getvalue()
            with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}, clear=True), \
                 patch.object(bot, "gemini_parts", return_value=[{"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav_bytes).decode()}}]):
                self.assertAlmostEqual(bot.voice("Hello India", wav_path), 0.5, places=2)

            pcm_path = Path(td) / "legacy.wav"
            self.assertAlmostEqual(bot.write_audio_bytes(b"\x00\x00" * 12000, "audio/l16", pcm_path), 0.5, places=2)

        # Frame text auto-fit
        im = Image.new("RGB", (1080, 1920), "#020d47")
        d = ImageDraw.Draw(im)
        wrapped, font, spacing = bot.fit_text(d, "Testing vertical frame text wrapping for AIRozana AI tips " * 3, bot.FONT)
        bbox = d.multiline_textbbox((0, 0), wrapped, font=font, align="center", spacing=spacing)
        self.assertLessEqual(bbox[2] - bbox[0], 920)
        self.assertLessEqual(bbox[3] - bbox[1], 1250)

        # HTML caption escaping and 1024-char cap
        cap = bot.format_caption_html("Title <x>", "AI & Tips", "Body " * 300, source_url="https://example.com/article")
        self.assertLessEqual(len(cap), 1024)
        self.assertNotIn("<x>", cap)
        self.assertIn("&lt;x&gt;", cap)

        # Telegram approval polling (group chat ID + long-poll timeout in body)
        captured = []

        def fake_post(url, body, headers=None, label=None, timeout=180):
            captured.append((body, timeout))
            if "getUpdates" in url:
                return {"ok": True, "result": [
                    {"update_id": 10, "callback_query": {"id": "cb1", "from": {"id": 555}, "message": {"chat": {"id": -100123}}, "data": "yes:run123"}},
                ]}
            return {"ok": True, "result": True}

        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "tok", "TELEGRAM_CHAT_ID": "-100123"}, clear=True), \
             patch.object(bot, "post_json", side_effect=fake_post):
            self.assertTrue(bot.wait_for_answer("run123", minutes=1))
        self.assertGreaterEqual(captured[0][0]["timeout"], 5)
        self.assertGreater(captured[0][1], captured[0][0]["timeout"])

        # Duplicate history filtering skips covered story
        stories = [
            _make_story(0, "Old Covered AI Tool Launch", "https://example.com/old"),
            _make_story(1, "Brand New AI Coding Helper", "https://example.com/new"),
        ]
        self.assertTrue(bot._is_already_covered(stories[0], {bot._norm_key("Old Covered AI Tool Launch")}))
        self.assertFalse(bot._is_already_covered(stories[1], {bot._norm_key("Old Covered AI Tool Launch")}))

    def test_8_feed_parsing_and_skipping_unverified_stories(self):
        atom_xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>New AI Assistant Released</title>
            <link rel="alternate" href="https://www.theverge.com/ai-assistant"/>
            <published>2026-12-28T06:00:00Z</published>
            <summary>&lt;p&gt;The company released a documented update to its AI assistant with faster summaries and clearer controls.&lt;/p&gt;</summary>
          </entry>
        </feed>"""
        parsed = bot.parse_feed(atom_xml, "The Verge AI", tier=2, direct_url=True)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["link"], "https://www.theverge.com/ai-assistant")
        self.assertIn("documented update", parsed[0]["summary"])

        # Unverified story (empty summary + failed article fetch) is skipped cleanly
        stories = [
            _make_story(0, "Unverified Headline Only", "https://news.google.com/rss/articles/abc", summary="", direct_url=False),
            _make_story(1, "Verified Tech Story", "https://blog.google/verified-story", source="Google AI Blog"),
        ]

        def fake_ask(prompt):
            if "DRAFT SCRIPT TO CHECK" in prompt:
                return {"ok": True, "reason": "Verified", "rejected_claims": []}
            self.assertIn("https://blog.google/verified-story", prompt)
            return {
                "skip": False,
                "index": 1,
                "topic": "Verified Tech Story",
                "title": "Verified Tech Story",
                "caption": "Google AI Blog ke mutabik...",
                "scenes": ["Google AI Blog ne detail share ki hai."],
            }

        with patch.object(bot, "ask", side_effect=fake_ask), \
             patch.object(bot, "extract_article_text", return_value=""):
            res = bot.make_script(stories, [])
        self.assertEqual(res["index"], 1)


if __name__ == "__main__":
    unittest.main()
