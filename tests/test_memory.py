import json
import os
import unittest
import urllib.error
from unittest.mock import patch

from ai_os_context.oss_embedding import DIMENSIONS, MODEL_ID
from ai_os_context.memory import (
    MemorySelectionStale, MemoryUnavailable, record_memory_selection, search_global_memory,
)


class _Response:
    def __init__(self, value):
        self._body = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._body


class MemoryTests(unittest.TestCase):
    def test_requires_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MemoryUnavailable):
                search_global_memory("browser-agent")

    def test_calls_rpc_and_bounds_limit(self):
        captured = {}

        def fake_urlopen(request, timeout=0):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return _Response(
                [
                    {
                        "chunk_id": "tool.browser-agent#001",
                        "document_id": "tool.browser-agent",
                        "score": 0.9,
                    }
                ]
            )

        with patch.dict(
            os.environ,
            {
                "AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                "AIOS_MEMORY_SUPABASE_KEY": "secret",
            },
            clear=True,
        ):
            with patch("ai_os_context.memory._embedding_for", return_value=None), patch("urllib.request.urlopen", side_effect=fake_urlopen):
                result = search_global_memory(
                    "browser-agent timeout",
                    limit=500,
                    tools=["browser-agent"],
                )

        self.assertEqual(
            captured["url"],
            "https://example.supabase.co/rest/v1/rpc/aios_memory_search",
        )
        self.assertEqual(captured["body"]["p_limit"], 50)
        self.assertEqual(captured["body"]["p_tools"], ["browser-agent"])
        self.assertIsNone(captured["body"]["p_query_embedding"])
        self.assertEqual(result["mode"], "lexical")
        self.assertEqual(result["count"], 1)

    def test_uses_local_oss_embedding_and_actual_vector_score(self):
        config = {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                  "AIOS_MEMORY_SUPABASE_KEY": "secret",
                  "OPENAI_API_KEY": "must-not-use",
                  "AIOS_MEMORY_EMBEDDING_ENDPOINT": "https://must-not-use.invalid"}
        vector = [0.1] * DIMENSIONS
        with patch.dict(os.environ, config, clear=True), \
                patch("ai_os_context.memory.embedding_for", return_value=vector) as infer, \
                patch("urllib.request.urlopen", return_value=_Response([{"vector_score": 0.8}])) as transport:
            result = search_global_memory("AIOS architecture")
        infer.assert_called_once_with("AIOS architecture", query=True)
        self.assertEqual(transport.call_count, 1)
        request = transport.call_args.args[0]
        self.assertIn("/rest/v1/rpc/aios_memory_search", request.full_url)
        self.assertEqual(json.loads(request.data)["p_query_embedding"], vector)
        self.assertEqual(result["mode"], "hybrid")
        self.assertEqual(result["embedding_model"], MODEL_ID)

    def test_legacy_vector_recomputed_and_empty_vector_scores_not_hybrid(self):
        config = {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                  "AIOS_MEMORY_SUPABASE_KEY": "secret"}
        with patch.dict(os.environ, config, clear=True), \
                patch("ai_os_context.memory.embedding_for", return_value=[0.1] * DIMENSIONS) as infer, \
                patch("urllib.request.urlopen", return_value=_Response([{"vector_score": None}])) as transport:
            result = search_global_memory("AIOS architecture", query_embedding=[0.1] * 1536)
        infer.assert_called_once_with("AIOS architecture", query=True)
        self.assertEqual(len(json.loads(transport.call_args.args[0].data)["p_query_embedding"]), DIMENSIONS)
        self.assertEqual(result["mode"], "lexical")

    def test_vector_only_requires_model_identity(self):
        config = {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                  "AIOS_MEMORY_SUPABASE_KEY": "secret"}
        with patch.dict(os.environ, config, clear=True), patch("urllib.request.urlopen") as transport:
            with self.assertRaisesRegex(ValueError, "canonical OSS"):
                search_global_memory("", query_embedding=[0.1] * DIMENSIONS)
            transport.assert_not_called()

    def test_selection_only_sends_explicit_results_and_deduplicates(self):
        chosen = {"chunk_id": "selected#002", "source_commit": "current"}
        with patch.dict(os.environ, {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                                    "AIOS_MEMORY_SUPABASE_KEY": "sb_secret_test"}, clear=True):
            with patch("urllib.request.urlopen", return_value=_Response([
                {"chunk_id": "selected#002", "last_selected_at": "2026-10-09T00:00:00Z"}
            ])) as transport:
                result = record_memory_selection([chosen, chosen])
        request = transport.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/rpc/aios_memory_mark_selected"))
        self.assertEqual(json.loads(request.data), {"p_selections": [chosen], "p_scope": "global"})
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(result["count"], 1)
        self.assertEqual(transport.call_count, 1)

    def test_invalid_selection_never_reaches_database(self):
        for value in (None, [], {}, [None], [{"chunk_id": "x"}],
                      [{"chunk_id": "x", "source_commit": ""}],
                      [{"chunk_id": "x", "source_commit": "a"}] * 51):
            with self.subTest(value=value), patch("urllib.request.urlopen") as transport:
                with self.assertRaises(ValueError):
                    record_memory_selection(value)
                transport.assert_not_called()

    def test_stale_selection_does_not_retry_or_claim_success(self):
        with patch.dict(os.environ, {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                                    "AIOS_MEMORY_SUPABASE_KEY": "secret"}, clear=True):
            with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
                "https://example.supabase.co", 400, "stale", {}, None
            )) as transport:
                with self.assertRaises(MemorySelectionStale):
                    record_memory_selection([{"chunk_id": "x", "source_commit": "old"}])
                self.assertEqual(transport.call_count, 1)

    def test_missing_acknowledgement_is_not_success(self):
        with patch.dict(os.environ, {"AIOS_MEMORY_SUPABASE_URL": "https://example.supabase.co",
                                    "AIOS_MEMORY_SUPABASE_KEY": "secret"}, clear=True):
            with patch("urllib.request.urlopen", return_value=_Response([])):
                with self.assertRaises(MemoryUnavailable):
                    record_memory_selection([{"chunk_id": "x", "source_commit": "a"}])


if __name__ == "__main__":
    unittest.main()
