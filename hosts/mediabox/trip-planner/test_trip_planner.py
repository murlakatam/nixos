"""Tests for trip_planner.py, without network. Run from anywhere:
  python3 -B hosts/mediabox/trip-planner/test_trip_planner.py   (the photo test needs ffmpeg on PATH)
"""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trip_planner as t  # noqa: E402


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        t.main([str(a) for a in argv])
    return out.getvalue()


def weather(start, days):
    d = [str(dt.date.fromisoformat(start) + dt.timedelta(i)) for i in range(days)]
    daily = {k: [20] * days for k in ("temperature_2m_max", "temperature_2m_min", "apparent_temperature_max", "precipitation_sum", "precipitation_probability_max",
                                      "wind_speed_10m_max", "wind_gusts_10m_max", "wind_direction_10m_dominant", "uv_index_max")}
    daily.update(time=d, weather_code=[95] * days, sunrise=[x + "T05:48" for x in d], sunset=[x + "T20:00" for x in d])
    hourly = {k: [10] * 24 * days for k in ("temperature_2m", "precipitation_probability", "wind_speed_10m", "wind_direction_10m")}
    hourly.update(time=[f"{x}T{h:02}:00" for x in d for h in range(24)], weather_code=[0] * 24 * days)
    return {"daily": daily, "hourly": hourly}


class Trip(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "trip"
        run("init", self.dir)

    def page(self):
        run("build", self.dir)
        return (self.dir / "page.html").read_text()

    def test_example(self):
        p = self.page()
        self.assertIn('id="d1" data-comment="Sat 2"', p)
        self.assertIn("<em>No beach</em>", p)
        self.assertIn("query=Rose%20Bay%20NSW", p)
        self.assertIn("<b>dog on lead</b>", p)
        self.assertEqual(p.count("<summary>☕ Coffee"), 1)
        self.assertNotIn("[[", p)

    def test_init_keeps_an_existing_trip(self):
        with self.assertRaises(SystemExit):
            run("init", self.dir)

    def test_text_is_escaped_and_links_are_web_only(self):
        f = self.dir / "routes.txt"
        f.write_text(f.read_text().replace("Check out by 10am.", "<script>x</script>"))
        self.assertNotIn("<script>x", self.page())
        f.write_text(f.read_text().replace("https://www.artgallery.nsw.gov.au/", "javascript:x"))
        with self.assertRaises(SystemExit):
            self.page()

    def test_bad_lines_and_unknown_photos_stop_the_build(self):
        f = self.dir / "routes.txt"
        good = f.read_text()
        for bad in (good + "X|y\n", good + "S|no text\n", good.replace("|Arrive||", "|Arrive|nope|"), good.replace("R|dog", "R|cat")):
            f.write_text(bad)
            with self.assertRaises(SystemExit):
                self.page()

    def test_forecast(self):
        (self.dir / "weather.json").write_text(json.dumps(weather("2030-03-02", 2)))
        p = self.page()
        self.assertEqual(p.count('class="wx"'), 2)
        self.assertIn("☀️ 20° · Sunny", p)  # by the daytime hours, not the day's worst code
        self.assertIn("Sunrise 5:48am, sunset 8pm", p)
        (self.dir / "weather.json").write_text(json.dumps(weather("2030-03-03", 2)))
        with self.assertRaises(SystemExit):
            self.page()

    @unittest.skipUnless(shutil.which(t.FFMPEG), "no ffmpeg")
    def test_photo(self):
        t.ffmpeg("-f", "lavfi", "-i", "color=red:s=800x600", "-frames:v", 1, self.dir / "in.png")
        for _ in range(2):  # the second replaces the first
            run("photo", self.dir, "pier1", self.dir / "in.png", "The pier", "--artist", "Me")
        self.assertEqual(len(t.lines(self.dir / "photos.txt")), 1)
        f = self.dir / "routes.txt"
        f.write_text(f.read_text().replace("|Arrive||", "|Arrive|pier1|").replace("easy walk||", "easy walk|pier1 pier1|"))
        p = self.page()
        self.assertEqual(p.count("data:image/webp"), 1)
        self.assertIn("The pier: Me, own photo", p)

    def test_no_derivatives_is_refused(self):
        item = {"id": "x", "license": "by-nc-nd", "license_version": "2.0"}
        with mock.patch.object(t, "http", return_value=json.dumps(item).encode()), self.assertRaises(SystemExit):
            run("photo", self.dir, "a", "openverse:x", "c")

    def test_publish_once_then_replace(self):
        calls = []

        def http(url, method="GET", data=None, headers=None, tries=4):
            calls.append((method, url, data))
            return json.dumps({"url": "http://a/1", "edit_key": "SECRET", "comment_url": "http://a/1/comment#c"}).encode()
        with mock.patch.object(t, "http", http):
            out = run("publish", self.dir, "--feedback") + run("publish", self.dir) + run("reply", self.dir, 1, "done", "ok")
        self.assertEqual([c[0] for c in calls], ["POST", "PUT", "PUT", "PUT"])
        self.assertTrue(calls[0][1].endswith("/?feedback"))
        self.assertIn(b"if(true)", calls[1][2])
        self.assertNotIn("SECRET", out)
        self.assertNotIn(b"SECRET", calls[2][2])
        self.assertEqual((self.dir / "art.json").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
