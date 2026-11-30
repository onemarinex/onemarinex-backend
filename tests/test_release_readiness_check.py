"""F16-01/02/03: the read-only readiness script reports what it sees."""
import importlib.util
import pathlib
import unittest
from unittest.mock import patch

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "release_readiness_check.py"
spec = importlib.util.spec_from_file_location("release_readiness_check", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

ORIGIN = "https://heyports.com"


def server(echo_any_origin):
    def respond(method, url, headers=None, data=None):
        if method == "OPTIONS":
            origin = headers["Origin"]
            if origin == ORIGIN or echo_any_origin:
                return 200, {"access-control-allow-origin": origin, "access-control-allow-credentials": "true"}
            return 400, {}
        return (401, {}) if method == "POST" else (404, {})
    return respond


class ReadinessScriptTests(unittest.TestCase):
    def test_suffix_trusting_cors_fails_and_explicit_origins_pass(self):
        with patch.object(check, "_request", server(echo_any_origin=True)):
            self.assertFalse(check.check_cors("https://api", ORIGIN)["lookalike DigitalOcean origin refused"])
            self.assertEqual(check.main(["--api", "https://api", "--origin", ORIGIN]), 1)
        with patch.object(check, "_request", server(echo_any_origin=False)):
            self.assertTrue(all(check.check_cors("https://api", ORIGIN).values()))
            self.assertEqual(check.main(["--api", "https://api", "--origin", ORIGIN]), 0)

    def test_open_upload_fails(self):
        with patch.object(check, "_request", lambda *a, **k: (200, {})):
            self.assertFalse(check.check_upload("https://api")["unauthenticated upload refused"])


if __name__ == "__main__":
    unittest.main()
