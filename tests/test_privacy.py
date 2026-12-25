"""Run with python -m unittest discover -s tests. No provider requests or real meetings."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import config


class PrivacyTests(unittest.TestCase):
    def test_first_run_does_not_import_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            (root / "aliyunkey.txt").write_text("test-only")
            (root / "test_qwen_llm.py").write_text("Bearer sk-testonly")
            with patch.multiple(
                config, ROOT_DIR=root, DATA_DIR=data, CONFIG_PATH=data / "config.json",
                MEETINGS_DIR=data / "meetings", LOGS_DIR=data / "logs",
                _cached_config=None, _cached_mtime_ns=-1,
            ), patch.dict(os.environ, DASHSCOPE_API_KEY="test-only", SILICONFLOW_API_KEY="test-only"):
                cfg = config.load_config()
                self.assertFalse(cfg.auto_record_tencent)
                self.assertFalse(cfg.aliyun_api_key or cfg.llm_api_key or cfg.openai_asr_api_key)
                if os.name == "posix":
                    self.assertEqual(config.CONFIG_PATH.stat().st_mode & 0o777, 0o600)

    def test_no_partial_key_in_settings(self):
        key = "sample-credential-for-testing"
        cfg = config.AppConfig(aliyun_api_key=key, llm_api_key=key, openai_asr_api_key=key)
        settings = config.get_masked_settings_dict(cfg)
        for name in ("aliyun_api_key", "openai_asr_api_key", "llm_api_key"):
            self.assertEqual(settings[name], "")
            self.assertEqual(settings[name + "_masked"], "***")

    def test_key_reuse_is_limited_to_saved_endpoint(self):
        saved = "https://example.org/v1"
        for blank in ("", None, "***"):
            self.assertEqual(config.resolve_api_key(blank, "old", saved + "/", saved), "old")
            for target in ("https://example.org/v2", "https://example.net/v1", "http://localhost:8000"):
                self.assertEqual(config.resolve_api_key(blank, "old", target, saved), "")
                self.assertEqual(config.resolve_api_key("new", "old", target, saved), "new")

    def test_only_local_http_is_allowed(self):
        for url in ("http://example.org", "https://user@example.invalid", "https://example.org/?key=test"):
            with self.assertRaises(ValueError):
                config.validate_and_normalize_http_url(url)
        local = "http://127.0.0.1:8000/v1"
        self.assertEqual(config.validate_and_normalize_http_url(local), local)
