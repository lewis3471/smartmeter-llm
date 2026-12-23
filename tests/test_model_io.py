#!/usr/bin/env python3
"""Modelldatei: kompakt, verlustarm, nie zu gross fuer GitHub.  Lauf:
    .venv/bin/python tests/test_model_io.py

Hintergrund (Issue #16): model.npz lag mit 100,7 MB knapp unter GitHubs
100-MiB-Grenze, das naechste Retrain waere erst beim Push gescheitert.
"""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ocr"))
import model_io as M  # noqa: E402
from extractor import prep_cell  # noqa: E402
from local_reader import LocalReader  # noqa: E402


def zellen(n):
    rng = np.random.default_rng(1)
    X = np.array([prep_cell(c) for c in
                  rng.integers(40, 200, (n, 32, 20)).astype(np.float32)])
    return X / np.linalg.norm(X, axis=1, keepdims=True)


class ModelIoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / M.MODEL_NAME
        self.X = zellen(4)
        self.y = np.array(["3", "_", "8", "-"])
        self.slots = np.array([1, 6, 2, 7])
        self.anchor = np.arange(6, dtype=np.uint8).reshape(2, 3)

    def save(self, **kw):
        return M.save(self.path, self.X, self.y, self.slots, self.anchor, **kw)

    def test_laden_liefert_originale_und_verschobene_kopien(self):
        self.save()
        X, y, slots, anchor = M.load(self.path)
        # Leere Zellen ("_") bekommen keine Kopien
        self.assertEqual(y.tolist(), list("3_8-") + list("3388--"))
        self.assertEqual(slots.tolist(), [1, 6, 2, 7, 1, 1, 2, 2, 7, 7])
        np.testing.assert_array_equal(anchor, self.anchor)
        self.assertEqual(X.dtype, np.float32)
        self.assertGreater((X[:4] * self.X).sum(axis=1).min(), 0.9999)
        np.testing.assert_allclose(np.linalg.norm(X, axis=1), 1, atol=1e-5)
        original = X[0].reshape(32, 20)
        for zeile, schub in ((4, -1), (5, 1)):
            soll = np.roll(original, schub, axis=1)
            soll[:, -1 if schub < 0 else 0] = 0
            np.testing.assert_allclose(X[zeile], soll.ravel() / np.linalg.norm(soll), atol=1e-6)

    def test_zu_grosses_modell_laesst_das_alte_liegen(self):
        self.save()
        vorher = self.path.read_bytes()
        self.X = self.X[::-1]
        with self.assertRaises(M.ModelTooLarge):
            self.save(max_bytes=100)
        self.assertEqual(self.path.read_bytes(), vorher)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [M.MODEL_NAME])

    def test_ausgelieferte_modelle(self):
        repo, addon = (ROOT / d / "ocr" / M.MODEL_NAME for d in ("scripts", "smartmeter_llm"))
        self.assertLess(repo.stat().st_size, M.MAX_MODEL_BYTES)
        self.assertEqual(repo.read_bytes(), addon.read_bytes())
        reader = LocalReader(repo)
        # Jede Ziffer muss es irgendwo geben, sonst ist sie nie lesbar
        self.assertLessEqual(set("0123456789-_"), set(reader.y.tolist()))


if __name__ == "__main__":
    unittest.main()
