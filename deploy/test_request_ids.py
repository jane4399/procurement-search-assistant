"""Proxy Request-ID contracts; no production listeners, secrets, or data used.

Run: backend/.venv/bin/python -m unittest discover -s deploy -p 'test_request_ids.py'
"""
from pathlib import Path
import re
import unittest


DEPLOY = Path(__file__).parent
TEMPLATES = {
    "nginx.conf.template": 1,
    "nginx.home.conf.template": 3,
    "nginx.office.conf.template": 3,
}


def source(name):
    return (DEPLOY / name).read_text(encoding="utf-8")


def server_blocks(text):
    # All server directives in these templates are top-level, one per line.
    return re.split(r"(?m)^server\s*\{", text)[1:]


class ProxyRequestIDTests(unittest.TestCase):
    def test_upstream_id_preserved_with_server_generated_fallback(self):
        for name in TEMPLATES:
            with self.subTest(template=name):
                text = source(name)
                maps = re.findall(
                    r"map\s+\$upstream_http_x_request_id\s+"
                    r"\$procurement_response_request_id\s*\{([^}]+)\}", text,
                )
                self.assertEqual(len(maps), 1)
                self.assertEqual(maps[0].split(), [
                    "default", "$upstream_http_x_request_id;", '""', "$request_id;",
                ])
                self.assertNotIn("$http_x_request_id", text)
                self.assertLess(text.index("map "), text.index("server {"))

    def test_exactly_one_request_id_header_for_every_server_and_status(self):
        for name, expected_servers in TEMPLATES.items():
            with self.subTest(template=name):
                text = source(name)
                blocks = server_blocks(text)
                self.assertEqual(len(blocks), expected_servers)
                # Hiding the upstream header avoids a duplicate when add_header
                # publishes either that original ID or the nginx fallback ID.
                self.assertEqual(text.count("proxy_hide_header X-Request-ID;"), 1)
                self.assertLess(text.index("proxy_hide_header "), text.index("server {"))
                self.assertNotRegex(text, r"proxy_pass_header\s+X-Request-ID")
                for number, block in enumerate(blocks):
                    with self.subTest(server=number):
                        headers = re.findall(r"add_header\s+X-Request-ID\s+([^;]+);", block)
                        self.assertEqual(headers, ["$procurement_response_request_id always"])
                        # A future location-level add_header would shadow the
                        # server-level header on nginx 1.28; make that explicit.
                        self.assertNotRegex(block, r"(?s)location\s+[^{}]+\{[^}]*add_header")

    def test_correlated_access_logs_exclude_query_body_and_client_headers(self):
        expected_variables = {
            "$time_iso8601", "$procurement_response_request_id", "$request_method",
            "$uri", "$status", "$request_time",
        }
        for name in TEMPLATES:
            with self.subTest(template=name):
                text = source(name)
                formats = re.findall(r"log_format\s+procurement_request\s+([^;]+);", text)
                self.assertEqual(len(formats), 1)
                self.assertTrue(formats[0].startswith("escape=json\n"))
                self.assertEqual(set(re.findall(r"\$\w+", formats[0])), expected_variables)
                # Server-level access_log overrides the image's inherited
                # combined format (which would otherwise include query strings).
                for number, block in enumerate(server_blocks(text)):
                    with self.subTest(server=number):
                        logs = re.findall(r"access_log\s+([^;]+);", block)
                        self.assertEqual(logs, ["/dev/stdout procurement_request"])


if __name__ == "__main__":
    unittest.main()
