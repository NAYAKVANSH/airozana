"""Unit and integration tests for AIRozana (last30days-skill, grounding, video, Telegram)."""
import base64
import io
import json
import os
import subprocess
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
import research  # noqa: E402
import video  # noqa: E402


def _make_story(idx, title, link, source="TechCrunch AI", summary=None, tier=2, direct_url=True, origin="rss-feed"):
    return {
        "title": title,
        "link": link,
        "source": source,
        "origin": origin,
        "pub_date": "Mon, 28 Dec 2026 08:00:00 GMT",
        "summary": summary
        if summary is not None
        else (
            f"{source} reports verified details about {title}. "
            "The update includes clear technical context and official documentation."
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
    def test_01_rejects_fabricated_product_version_deterministically(self):
        story = _make_story(
            0,
            "Apple updates Siri summarization controls",
            "https://techcrunch.com/apple-siri-update",
            summary="Apple shared updated summarization controls for Siri without announcing a new version number.",
        )
        draft = {
            "index": 0,
            "topic": "Apple Siri update",
            "title": "iOS 27.3 brings crazy new Siri AI!",
            "caption": "Apple launched iOS 27.3 today.",
            "scenes": ["Dosto iOS 27.3 aa gaya hai.", "Isme naye Siri controls milte hain."],
        }
        with patch.object(bot, "ask") as mock_ask:
            ok, reason, claims = bot.review_script(story, story["summary"], draft, "2026-12-28")
        self.assertFalse(ok)
        self.assertIn("iOS 27.3", reason)
        self.assertTrue(any("iOS 27.3" in c for c in claims))
        mock_ask.assert_not_called()

    def test_02_rejects_unsupported_feature_announcement(self):
        story = _make_story(
            0,
            "Meta updates WhatsApp privacy settings page",
            "https://www.theverge.com/whatsapp-privacy",
            source="The Verge AI",
            summary="Meta refreshed the layout of WhatsApp's existing privacy settings menu.",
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
            "reason": "WhatsApp incognito mode for AI chats is unsupported by the source.",
            "rejected_claims": ["Meta launched WhatsApp incognito mode for AI chats"],
        }
        with patch.object(bot, "ask", return_value=reviewer_reply):
            ok, reason, claims = bot.review_script(story, story["summary"], draft, "2026-12-28")
        self.assertFalse(ok)
        self.assertIn("incognito", reason.lower())
        self.assertEqual(claims, ["Meta launched WhatsApp incognito mode for AI chats"])

    def test_03_selects_different_story_after_rejection_max_three_attempts(self):
        stories = [_make_story(i, f"Distinct Fact {i}", f"https://example.com/fact-{i}") for i in range(5)]
        drafted_urls = []

        def fake_ask(prompt):
            if "DRAFT SCRIPT TO CHECK" in prompt:
                return {"ok": False, "reason": "Unsupported claim", "rejected_claims": ["claim X"]}
            for st in stories:
                if st["link"] in prompt:
                    drafted_urls.append(st["link"])
                    return {
                        "skip": False,
                        "index": 0,
                        "topic": st["title"],
                        "title": st["title"],
                        "caption": "Source-backed summary.",
                        "scenes": ["Scene 1.", "Scene 2."],
                    }
            raise AssertionError("Prompt did not include story URL")

        with patch.object(bot, "gather_story_evidence", side_effect=lambda s: s["summary"]), \
             patch.object(bot, "ask", side_effect=fake_ask):
            with self.assertRaises(bot.ScriptRejectedError) as ctx:
                bot.make_script(stories, [], category="facts")

        self.assertEqual(len(drafted_urls), 3)
        self.assertEqual(len(set(drafted_urls)), 3)
        self.assertIn("All 3 distinct Interesting Facts attempt(s) were rejected", str(ctx.exception))

    def test_04_succeeds_after_earlier_rejection_on_different_story(self):
        stories = [
            _make_story(0, "Bad Story", "https://example.com/bad"),
            _make_story(1, "NASA discovers surprising moon halo", "https://www.nasa.gov/moon-halo", source="NASA News"),
        ]
        seen_urls = []

        def fake_ask(prompt):
            if "DRAFT SCRIPT TO CHECK" in prompt:
                return {"ok": True, "reason": "Verified", "rejected_claims": []}
            if "https://example.com/bad" in prompt:
                seen_urls.append("https://example.com/bad")
                return {
                    "skip": False,
                    "index": 0,
                    "topic": "Bad",
                    "title": "Fake iOS 27.3 launch",
                    "caption": "Mentions iOS 27.3.",
                    "scenes": ["iOS 27.3 aa gaya."],
                }
            seen_urls.append("https://www.nasa.gov/moon-halo")
            return {
                "skip": False,
                "index": 1,
                "topic": "NASA moon halo",
                "title": "NASA moon halo discovery",
                "caption": "NASA News ke mutabik moon corona capture hua.",
                "scenes": ["NASA News ke mutabik yeh rare moon halo hai."],
            }

        with patch.object(bot, "gather_story_evidence", side_effect=lambda s: s["summary"]), \
             patch.object(bot, "ask", side_effect=fake_ask):
            res = bot.make_script(stories, [], category="facts")
        self.assertEqual(seen_urls, ["https://example.com/bad", "https://www.nasa.gov/moon-halo"])
        self.assertEqual(res["index"], 1)
        self.assertEqual(res["category"], "facts")

    def test_05_telegram_alerts_include_category_and_clear_reason(self):
        alert_rej = bot.format_failure_alert(bot.ScriptRejectedError("3 attempts rejected"), category="facts")
        self.assertIn("Interesting Facts", alert_rej)
        self.assertIn("No verified script approved", alert_rej)
        alert_gem = bot.format_failure_alert(bot.GeminiUnavailableError("all down"), category="podcast")
        self.assertIn("Podcast Highlights", alert_gem)
        self.assertIn("Gemini temporarily unavailable", alert_gem)

    def test_06_gemini_fallback_on_temp_errors_and_no_retry_on_perm_errors(self):
        for code in (429, 500, 502, 503, 504):
            calls, sleeps = [], []

            def fake_post(url, body, headers=None, label=None, timeout=45):
                calls.append((label, timeout))
                if "gemini-3.8-flash" in url:
                    raise _http_err(url, code)
                return {"candidates": [{"content": {"parts": [
                    {"thought": True, "text": "reasoning"},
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
            self.assertEqual(len(sleeps), 2)

        for perm_code in (400, 401, 403, 404):
            calls = []
            with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}, clear=True), \
                 patch.object(bot, "post_json", side_effect=lambda u, *a, **k: (calls.append(k.get("label")), (_ for _ in ()).throw(_http_err(u, perm_code)))), \
                 patch("time.sleep"):
                with self.assertRaises(RuntimeError) as ctx:
                    bot.ask("test")
                self.assertNotIsInstance(ctx.exception, bot.GeminiUnavailableError)
            self.assertEqual(calls, ["Gemini (gemini-3.8-flash)"])

    def test_07_last30days_wrapper_parses_real_schema_and_honest_status(self):
        with tempfile.TemporaryDirectory() as td:
            fake_script = Path(td) / "last30days.py"
            fake_script.write_text("# stub\n", encoding="utf-8")
            fake_json = json.dumps({
                "schema_version": "1.4",
                "query": "surprising science discovery",
                "generated_at": "2026-12-28T13:00:00Z",
                "window_days": 14,
                "source_status": {
                    "reddit": "unreachable",
                    "hackernews": "ok",
                    "youtube": "skipped-unconfigured",
                },
                "clusters": [],
                "results": [
                    {
                        "source": "hackernews",
                        "title": "New ocean microbe discovery published in Nature",
                        "url": "https://www.nature.com/articles/example",
                        "published_at": "2026-12-27",
                        "summary": "Researchers reported a surprising deep-ocean microbe with unusual chemistry.",
                        "engagement": {"points": 142, "comments": 31},
                        "relevance_score": 0.91,
                    },
                    {
                        "source": "reddit",
                        "title": "Random unverified rumor post",
                        "url": "https://random-blog.invalid/rumor",
                        "published_at": "2026-12-27",
                        "summary": "Unconfirmed claim.",
                        "engagement": {"score": 9999},
                        "relevance_score": 0.7,
                    },
                ],
            })
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")
            with patch("subprocess.run", return_value=fake_proc) as mock_run:
                res = research.run_last30days("facts", script_path=fake_script)
            called_cmd = mock_run.call_args[0][0]
            self.assertIn("--research-only", called_cmd)
            self.assertIn("--emit=json", called_cmd)
            self.assertIn("--no-browser-cookies", called_cmd)
            self.assertEqual(res["source_status"]["reddit"], "unreachable")
            self.assertEqual(res["source_status"]["hackernews"], "ok")
            # Credible Nature link must outrank high-engagement unverified rumor!
            ranked = research.rank_candidates(res["stories"], [], "facts")
            self.assertEqual(ranked[0]["link"], "https://www.nature.com/articles/example")
            self.assertTrue(ranked[0]["credible_url"])
            self.assertFalse(ranked[1]["credible_url"])

    def test_08_last30days_missing_script_degrades_gracefully(self):
        res = research.run_last30days("podcast", script_path="/nonexistent/last30days.py")
        self.assertFalse(res["available"])
        self.assertEqual(res["source_status"], {"last30days": "skipped-uninstalled"})
        self.assertEqual(res["stories"], [])

    def test_09_separate_category_histories_and_telegram_callback_scoping(self):
        with tempfile.TemporaryDirectory() as td:
            f_hist = Path(td) / "history_facts.txt"
            p_hist = Path(td) / "history_podcast.txt"
            leg = Path(td) / "history.txt"
            leg.write_text("Old Legacy Topic\n", encoding="utf-8")
            with patch.dict(bot.CATEGORIES["facts"], {"history_file": f_hist}), \
                 patch.dict(bot.CATEGORIES["podcast"], {"history_file": p_hist}), \
                 patch.object(bot, "LEGACY_HISTORY", leg):
                bot.save_history("facts", "Fact Topic One")
                bot.save_history("podcast", "Podcast Episode One")
                facts_hist = bot.load_history("facts")
                pod_hist = bot.load_history("podcast")
                self.assertIn("Fact Topic One", facts_hist)
                self.assertNotIn("Podcast Episode One", facts_hist)
                self.assertIn("Podcast Episode One", pod_hist)
                self.assertNotIn("Fact Topic One", pod_hist)
                self.assertIn("Old Legacy Topic", facts_hist)

        # Telegram approval matches category-scoped callback_data (`yes:podcast:run99`)
        def fake_post(url, body, headers=None, label=None, timeout=180):
            if "getUpdates" in url:
                return {"ok": True, "result": [
                    {"update_id": 1, "callback_query": {"id": "cb_wrong", "from": {"id": 555}, "message": {"chat": {"id": -100123}}, "data": "no:facts:run99"}},
                    {"update_id": 2, "callback_query": {"id": "cb_right", "from": {"id": 555}, "message": {"chat": {"id": -100123}}, "data": "yes:podcast:run99"}},
                ]}
            return {"ok": True, "result": True}

        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "tok", "TELEGRAM_CHAT_ID": "-100123"}, clear=True), \
             patch.object(bot, "post_json", side_effect=fake_post):
            self.assertTrue(bot.wait_for_answer("run99", minutes=1, category="podcast"))

    def test_10_cinematic_video_assets_subtitles_and_music(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Scene frame dimensions and visual rendering
            frame = video.draw_scene_frame("Did you know octopuses have three hearts?", 0, 5, "facts", source_label="NASA News")
            self.assertEqual(frame.size, (1080, 1920))
            # ASS subtitle timing & cue generation
            ass = video.build_ass_subtitles(["Hook sentence with six words here.", "Second short point."], [3.0, 2.0], "facts", td_path / "captions.ass")
            ass_text = ass.read_text(encoding="utf-8")
            self.assertIn("Dialogue: 0,", ass_text)
            self.assertIn("0:00:00.00", ass_text)
            # Synthesized royalty-free ambient music WAV
            mus = video.synthesize_ambient_music(2.0, "podcast", td_path / "bg.wav")
            with wave.open(str(mus), "rb") as w:
                self.assertEqual(w.getnchannels(), 1)
                self.assertAlmostEqual(w.getnframes() / w.getframerate(), 2.0, places=1)
            # Full voice WAV + PCM round-trip
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x00\x00" * 12000)
            wav_path = td_path / "v.wav"
            with patch.dict(os.environ, {"GEMINI_API_KEY": "fake"}, clear=True), \
                 patch.object(bot, "gemini_parts", return_value=[{"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(buf.getvalue()).decode()}}]):
                self.assertAlmostEqual(bot.voice("Hi", wav_path), 0.5, places=2)

    def test_11_truncated_podcast_rss_recovery(self):
        truncated = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
            b'<channel><title>Hidden Brain</title>'
            b'<item><title>No Hard Feelings</title>'
            b'<link>https://hiddenbrain.org/</link>'
            b'<itunes:summary>Psychologists explore forgiveness and holding grudges.</itunes:summary>'
            b'<description><![CDATA[<p>Psychologists explore forgiveness and holding grudges.</p>]]></description>'
            b'</item>'
            b'<item><title>Truncated</title><description><![CDATA[cut off'
        )
        items = research.parse_feed(truncated, "Hidden Brain", tier=1, direct_url=True, limit=5)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "No Hard Feelings")

    def test_12_workflow_matrix_last30days_and_independent_jobs(self):
        wf = (ROOT / ".github" / "workflows" / "airozana.yml").read_text(encoding="utf-8")
        self.assertIn("mvanhorn/last30days-skill", wf)
        self.assertIn("yt-dlp", wf)
        self.assertIn("fail-fast: false", wf)
        self.assertIn("max-parallel: 1", wf)
        self.assertIn('cron: "17 0 * * *"', wf)
        self.assertIn('cron: "47 12 * * *"', wf)
        self.assertIn("history_${{ matrix.category }}.txt", wf)
        for secret in ("GEMINI_API_KEY", "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID"):
            self.assertIn(secret, wf)


if __name__ == "__main__":
    unittest.main()
