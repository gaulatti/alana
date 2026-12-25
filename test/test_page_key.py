"""The renderer key of an Alcántara program page: given only to that program's page, never logged."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import condell_render as cr  # noqa: E402

KEY = "alrk_" + "k" * 43
OTHER = "alrk_" + "o" * 43


class PageKeyTests(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp()
        os.write(handle, json.dumps({"modoitaliano.tv": KEY, "a b": OTHER, "bad": "nope"}).encode())
        os.close(handle)
        self.env = {"ALANA_PAGE_KEYS_FILE": self.path}

    def tearDown(self):
        os.unlink(self.path)

    def key(self, url, **extra):
        return cr.page_key(url, {**self.env, **extra})

    def test_a_program_page_gets_its_own_key(self):
        self.assertEqual(self.key("https://alcantara.gaulatti.com/program/modoitaliano.tv"), KEY)
        self.assertEqual(self.key("https://alcantara.gaulatti.com/program/a%20b"), OTHER)

    def test_no_key_for_another_origin_path_or_program(self):
        for url in (
            "https://evil.example/program/modoitaliano.tv",
            "http://alcantara.gaulatti.com/program/modoitaliano.tv",
            "https://alcantara.gaulatti.com.evil.example/program/modoitaliano.tv",
            "https://alcantara.gaulatti.com/program/modoitaliano.tv/extra",
            "https://alcantara.gaulatti.com/other/modoitaliano.tv",
            "https://alcantara.gaulatti.com/program/modoitaliano.tv?next=https://evil.example",
            "https://alcantara.gaulatti.com/program/modoitaliano.tv#key=x",
            "https://alcantara.gaulatti.com/program/fifthbell",
            "https://alcantara.gaulatti.com/program/bad",
            "not a url",
        ):
            self.assertEqual(self.key(url), "", url)

    def test_the_origin_is_configurable(self):
        self.assertEqual(self.key("http://frontend.test/program/modoitaliano.tv",
                                  ALANA_PAGE_KEY_ORIGIN="http://frontend.test/"), KEY)

    def test_no_file_or_a_broken_one_means_no_key(self):
        url = "https://alcantara.gaulatti.com/program/modoitaliano.tv"
        self.assertEqual(cr.page_key(url, {}), "")
        self.assertEqual(cr.page_key(url, {"ALANA_PAGE_KEYS_FILE": "/nonexistent/keys.json"}), "")
        Path(self.path).write_text("[not, json")
        self.assertEqual(self.key(url), "")
        Path(self.path).write_text('["a list"]')
        self.assertEqual(self.key(url), "")

    def test_the_launcher_environment_carries_the_key_only_when_there_is_one(self):
        order = {"spec": {"url": "https://alcantara.gaulatti.com/program/modoitaliano.tv", "width": 1920,
                          "height": 1080, "fps": 30, "videoKbps": 6000, "audioKbps": 192}, "outputs": []}
        previous = os.environ.get("ALANA_PAGE_KEYS_FILE")
        os.environ["ALANA_PAGE_KEYS_FILE"] = self.path
        try:
            self.assertEqual(cr.launcher_environment(order)["CHANNEL_BROWSER_KEY"], KEY)
            order["spec"]["url"] = "https://example.com/page"
            self.assertNotIn("CHANNEL_BROWSER_KEY", cr.launcher_environment(order))
        finally:
            if previous is None:
                del os.environ["ALANA_PAGE_KEYS_FILE"]
            else:
                os.environ["ALANA_PAGE_KEYS_FILE"] = previous


if __name__ == "__main__":
    unittest.main()
