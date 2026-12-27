"""Unit tests for scripts.contributions."""

from __future__ import annotations

from datetime import date, timedelta
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import contributions as contrib  # noqa: E402


def _make_payload(weeks: list[list[dict[str, object]]]) -> dict[str, object]:
    total = sum(
        int(day["contributionCount"])
        for week in weeks
        for day in week
    )
    return {
        "data": {
            "user": {
                "contributionsCollection": {
                    "contributionCalendar": {
                        "totalContributions": total,
                        "weeks": [
                            {"contributionDays": week}
                            for week in weeks
                        ],
                    }
                }
            }
        }
    }


def _mock_urlopen_response(body: dict[str, object]) -> MagicMock:
    encoded = json.dumps(body).encode("utf-8")
    response = MagicMock()
    response.read.return_value = encoded
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


class ParseAndStatsTests(unittest.TestCase):
    def test_empty_first_week_and_partial_weeks(self) -> None:
        payload = _make_payload(
            [
                [],
                [
                    {"date": "2026-01-07", "contributionCount": 2, "weekday": 3},
                    {"date": "2026-01-10", "contributionCount": 5, "weekday": 6},
                ],
                [
                    {"date": "2026-01-11", "contributionCount": 1, "weekday": 0},
                ],
            ]
        )
        days = contrib.parse_days(payload)
        self.assertEqual(len(days), 3)
        self.assertEqual(days[0], contrib.Day("2026-01-07", 2, 1, 3))
        self.assertEqual(days[1], contrib.Day("2026-01-10", 5, 1, 6))
        self.assertEqual(days[2], contrib.Day("2026-01-11", 1, 2, 0))

    def test_streak_across_weeks(self) -> None:
        days = [
            contrib.Day("2026-01-02", 1, 0, 5),
            contrib.Day("2026-01-03", 3, 0, 6),
            contrib.Day("2026-01-04", 2, 1, 0),
            contrib.Day("2026-01-05", 4, 1, 1),
            contrib.Day("2026-01-06", 0, 1, 2),
            contrib.Day("2026-01-07", 2, 1, 3),
            contrib.Day("2026-01-08", 1, 1, 4),
        ]
        stats = contrib.compute_stats(days)
        self.assertEqual(stats.total, 13)
        self.assertEqual(stats.longest_streak, 4)
        self.assertEqual(stats.busiest, contrib.Day("2026-01-05", 4, 1, 1))

    def test_streak_breaks_on_missing_date_gap(self) -> None:
        days = [
            contrib.Day("2026-03-01", 2, 0, 0),
            contrib.Day("2026-03-02", 2, 0, 1),
            # 2026-03-03 omitted
            contrib.Day("2026-03-04", 2, 0, 3),
        ]
        stats = contrib.compute_stats(days)
        self.assertEqual(stats.longest_streak, 2)

    def test_zero_contributions(self) -> None:
        days = [
            contrib.Day("2026-01-04", 0, 0, 0),
            contrib.Day("2026-01-05", 0, 0, 1),
            contrib.Day("2026-01-06", 0, 0, 2),
        ]
        stats = contrib.compute_stats(days)
        self.assertEqual(stats.total, 0)
        self.assertEqual(stats.longest_streak, 0)
        self.assertIsNone(stats.busiest)

        empty_stats = contrib.compute_stats([])
        self.assertEqual(empty_stats.total, 0)
        self.assertEqual(empty_stats.longest_streak, 0)
        self.assertIsNone(empty_stats.busiest)

    def test_busiest_day_tie_picks_first(self) -> None:
        later = contrib.Day("2026-08-24", 34, 1, 1)
        earlier = contrib.Day("2026-08-17", 34, 0, 1)
        stats = contrib.compute_stats([later, earlier])
        self.assertEqual(stats.busiest, earlier)


class RenderSvgTests(unittest.TestCase):
    def _assert_valid_svg(self, svg: str, expected_total: int) -> ET.Element:
        self.assertLess(len(svg.encode("utf-8")), 250_000)
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertEqual(root.attrib.get("viewBox"), "0 0 1200 460")
        self.assertEqual(root.attrib.get("role"), "img")

        ns = {"svg": "http://www.w3.org/2000/svg"}
        title = root.find("svg:title", ns)
        desc = root.find("svg:desc", ns)
        self.assertIsNotNone(title)
        self.assertIsNotNone(desc)
        assert desc is not None and desc.text is not None
        self.assertIn(str(expected_total), desc.text)

        forbidden_tags = {
            "script",
            "foreignObject",
            "animate",
            "animateTransform",
            "animateMotion",
            "set",
        }
        for elem in root.iter():
            local_tag = elem.tag.split("}")[-1]
            self.assertNotIn(local_tag, forbidden_tags)
            self.assertNotIn("style", elem.attrib)
            self.assertNotIn("transform", elem.attrib)
            self.assertNotIn("href", elem.attrib)
            self.assertNotIn("{http://www.w3.org/1999/xlink}href", elem.attrib)

        return root

    def test_xml_validity_and_determinism(self) -> None:
        days = [
            contrib.Day("2026-05-12", 0, 0, 2),
            contrib.Day("2026-05-13", 3, 0, 3),
            contrib.Day("2026-05-14", 12, 0, 4),
            contrib.Day("2026-05-15", 12, 0, 5),
        ]
        stats = contrib.compute_stats(days)
        svg1 = contrib.render_svg(days, stats)
        svg2 = contrib.render_svg(days, stats)
        self.assertEqual(svg1, svg2)
        self._assert_valid_svg(svg1, stats.total)
        self.assertIn("14 Mayıs · 12", svg1)
        self.assertIn("Katkı şehri", svg1)
        self.assertIn("Her bina bir gün", svg1)
        # Only one amber busiest building should be rendered even with a tie.
        self.assertEqual(svg1.count('class="lbt"'), 1)

    def test_zero_contributions_svg(self) -> None:
        days = [contrib.Day("2026-01-04", 0, 0, 0)]
        stats = contrib.compute_stats(days)
        svg = contrib.render_svg(days, stats)
        self._assert_valid_svg(svg, 0)
        self.assertNotIn('class="b"', svg)
        self.assertNotIn('class="beacon"', svg)
        self.assertIn("—", svg)

    def test_54_weeks_all_max_fit_inside_viewbox(self) -> None:
        start = date(2025, 12, 28)
        days: list[contrib.Day] = []
        for week_index in range(54):
            for weekday in range(7):
                current = start + timedelta(days=week_index * 7 + weekday)
                days.append(contrib.Day(current.isoformat(), 100, week_index, weekday))

        stats = contrib.compute_stats(days)
        svg = contrib.render_svg(days, stats)
        root = self._assert_valid_svg(svg, stats.total)

        point_pattern = re.compile(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
        for elem in root.iter():
            points = elem.attrib.get("points")
            if not points:
                continue
            for x_str, y_str in point_pattern.findall(points):
                x, y = float(x_str), float(y_str)
                self.assertGreaterEqual(x, 0.0)
                self.assertLessEqual(x, 1200.0)
                self.assertGreaterEqual(y, 0.0)
                self.assertLessEqual(y, 460.0)

        self.assertEqual(svg.count('class="lbt"'), 1)

    def test_sample_json_renders(self) -> None:
        sample_path = REPO_ROOT / "sample.json"
        if not sample_path.exists():
            self.skipTest("sample.json not present")
        payload = json.loads(sample_path.read_text(encoding="utf-8"))
        days = contrib.parse_days(payload)
        stats = contrib.compute_stats(days)
        self.assertEqual(stats.total, sum(d.count for d in days))
        self.assertIsNotNone(stats.busiest)
        assert stats.busiest is not None
        self.assertEqual(stats.busiest.date, "2026-10-23")
        self.assertEqual(stats.busiest.count, 44)
        svg = contrib.render_svg(days, stats)
        self._assert_valid_svg(svg, stats.total)
        self.assertIn("23 Ekim · 44", svg)


class FetchAndCliTests(unittest.TestCase):
    def test_fetch_calendar_sends_variable_and_bearer_token(self) -> None:
        payload = _make_payload(
            [[{"date": "2026-01-04", "contributionCount": 3, "weekday": 0}]]
        )
        mock_response = _mock_urlopen_response(payload)

        with patch("urllib.request.urlopen", return_value=mock_response) as mock_open:
            result = contrib.fetch_calendar("octocat", "secret-token-value")

        self.assertEqual(result, payload)
        mock_open.assert_called_once()
        request = mock_open.call_args.args[0]
        timeout = mock_open.call_args.kwargs.get("timeout")
        self.assertEqual(request.full_url, "https://api.github.com/graphql")
        self.assertEqual(timeout, 30)
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token-value")
        sent_body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent_body["variables"], {"login": "octocat"})
        self.assertNotIn("octocat", sent_body["query"])

    def test_fetch_calendar_raises_on_graphql_errors(self) -> None:
        payload = {"errors": [{"message": "API rate limit exceeded"}]}
        mock_response = _mock_urlopen_response(payload)

        with patch("urllib.request.urlopen", return_value=mock_response):
            with self.assertRaises(contrib.GraphQLError) as ctx:
                contrib.fetch_calendar("octocat", "secret-token-value")

        self.assertIn("API rate limit exceeded", str(ctx.exception))
        self.assertNotIn("secret-token-value", str(ctx.exception))

    def test_fetch_calendar_raises_on_missing_user(self) -> None:
        payload = {"data": {"user": None}}
        mock_response = _mock_urlopen_response(payload)

        with patch("urllib.request.urlopen", return_value=mock_response):
            with self.assertRaises(contrib.GraphQLError) as ctx:
                contrib.fetch_calendar("missing-user", "secret-token-value")

        self.assertIn("missing-user", str(ctx.exception))
        self.assertNotIn("secret-token-value", str(ctx.exception))

    def test_main_offline_creates_parent_dirs_and_skips_write_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            input_path = root / "in.json"
            output_path = root / "nested" / "dir" / "city.svg"
            input_path.write_text(
                json.dumps(
                    _make_payload(
                        [[{"date": "2026-05-14", "contributionCount": 7, "weekday": 4}]]
                    )
                ),
                encoding="utf-8",
            )

            exit_code = contrib.main(
                ["--input", str(input_path), "--output", str(output_path)]
            )
            self.assertEqual(exit_code, 0)
            self.assertTrue(output_path.exists())
            ET.fromstring(output_path.read_text(encoding="utf-8"))

            bad_input = root / "bad.json"
            bad_output = root / "should_not_exist.svg"
            bad_input.write_text(json.dumps({"data": {"user": None}}), encoding="utf-8")
            with patch("sys.stderr", new=io.StringIO()):
                fail_code = contrib.main(
                    ["--input", str(bad_input), "--output", str(bad_output)]
                )
            self.assertEqual(fail_code, 1)
            self.assertFalse(bad_output.exists())


class OfficialTotalTests(unittest.TestCase):
    @staticmethod
    def _payload(calendar):
        return {"data": {"user": {"contributionsCollection": {"contributionCalendar": calendar}}}}

    def test_prefers_github_total(self):
        self.assertEqual(contrib.official_total(self._payload({"totalContributions": 12, "weeks": []}), 10), 12)

    def test_falls_back_to_daily_sum(self):
        self.assertEqual(contrib.official_total(self._payload({"weeks": []}), 10), 10)


if __name__ == "__main__":
    unittest.main()
