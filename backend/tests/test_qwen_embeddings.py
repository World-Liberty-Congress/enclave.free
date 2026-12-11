import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend/app"))
import store

spec = importlib.util.spec_from_file_location("migration", ROOT / "scripts/migrate_qwen.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


class QwenTests(unittest.TestCase):
    def setUp(self):
        for key, value in [("EMBEDDING_MODEL", "qwen-embed-text"), ("EMBEDDING_PROVIDER", "tinfoil")]:
            p = patch.object(store, key, value)
            p.start()
            self.addCleanup(p.stop)

    def test_reorders_provider_batch(self):
        with patch.object(store, "get_embedding_client") as get:
            get.return_value.embeddings.create.return_value.data = [
                SimpleNamespace(index=i, embedding=[float(i + 1)] * 1024) for i in [1, 0]
            ]
            self.assertEqual([v[0] for v in store.embed_texts(["a", "b"])], [1, 2])
            get.return_value.embeddings.create.assert_called_once_with(
                model="qwen-embed-text", input=["a", "b"])

    def test_refuses_wrong_shape_or_indices(self):
        with patch.object(store, "get_embedding_client") as get:
            for indices, dim in [([0, 1], 768), ([0, 0], 1024), ([1], 1024)]:
                get.return_value.embeddings.create.return_value.data = [
                    SimpleNamespace(index=i, embedding=[1.0] * dim) for i in indices
                ]
                with self.assertRaises(ValueError):
                    store.embed_texts(["a", "b"])

    def test_invalid_backfill_fails_before_sql(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.object(migration, "memory_rows") as rows, \
                patch.object(migration, "sql") as sql:
            path = Path(tmp) / "vectors.json"
            path.write_text('{"digest":"outdated","records":[]}')
            rows.return_value = [{"kind": "messages", "content": "changed"}]
            with self.assertRaisesRegex(ValueError, "Memory changed"):
                migration.apply_memory("postgres", path)
            sql.assert_not_called()

    def test_invalid_vectors_rejected(self):
        for value in [float("nan"), float("inf"), 0.0]:
            with patch.object(store, "embed_texts", return_value=[[value] * 1024]):
                with self.assertRaises(ValueError):
                    migration.embed(["example"])
