import unittest
from unittest.mock import patch


class QuitCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        import toggle_proxy
        self.mod = toggle_proxy
        self.mod.reset_quit_cleanup_state()

    def tearDown(self) -> None:
        self.mod.reset_quit_cleanup_state()

    def test_quit_with_proxy_on_stops_proxy_and_calls_turn_off(self) -> None:
        with patch.object(self.mod, "find_existing_mitmdump", return_value=1234), patch.object(
            self.mod, "load_config", return_value={"proxy_port": 8899}
        ), patch.object(
            self.mod,
            "turn_off",
            return_value={"ok": True, "stopped": True, "ofmanager": "relaunched"},
        ) as turn_off:
            result = self.mod.shutdown_proxy_on_quit()
        turn_off.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["ofmanager"], "relaunched")
        self.assertFalse(result.get("skipped"))

    def test_quit_with_proxy_off_does_not_restart_ofmanager(self) -> None:
        with patch.object(self.mod, "find_existing_mitmdump", return_value=None), patch.object(
            self.mod, "load_config", return_value={"proxy_port": 8899}
        ), patch.object(self.mod, "turn_off") as turn_off:
            result = self.mod.shutdown_proxy_on_quit()
        turn_off.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertTrue(result.get("skipped"))
        self.assertEqual(result["ofmanager"], "left as-is")

    def test_quit_cleanup_is_idempotent(self) -> None:
        with patch.object(self.mod, "find_existing_mitmdump", return_value=99), patch.object(
            self.mod, "load_config", return_value={}
        ), patch.object(
            self.mod,
            "turn_off",
            return_value={"ok": True, "stopped": True, "ofmanager": "relaunched"},
        ) as turn_off:
            first = self.mod.shutdown_proxy_on_quit()
            second = self.mod.shutdown_proxy_on_quit()
        turn_off.assert_called_once()
        self.assertTrue(first["stopped"])
        self.assertTrue(second.get("skipped"))
        self.assertEqual(second["ofmanager"], "already cleaned")


if __name__ == "__main__":
    unittest.main()
