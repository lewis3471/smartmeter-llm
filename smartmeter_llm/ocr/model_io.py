"""Modelldatei der kNN-Basis: kompakt speichern, beim Laden entfalten.

Bis 1.9.7 lag die fertige Suchbasis in model.npz: jede Zelle dreifach
(Original und zwei um 1 px verschobene Kopien) und als float16. Damit war die
Datei bei 100,7 MB, GitHub lehnt ab 100 MiB ab (Issue #16). Die Kopien folgen
eindeutig aus dem Original und die Zellen stammen aus 8-Bit-Bildern. Deshalb
stehen in der Datei nur die Originale als uint8, der Rest entsteht in load().

NEUER DATEINAME, weil der NUC das Modell direkt aus main zieht, oft bevor das
Add-on aktualisiert ist: 1.9.7 wuerde das neue Format unter dem alten Namen
nicht lesen koennen. Ohne model.npz behaelt es einfach sein letztes Modell.
"""

import os
from pathlib import Path

import numpy as np

from extractor import DEFAULT_CONFIG

MODEL_NAME = "model_v2.npz"
# GitHub warnt ab 50 MiB und lehnt ab 100 MiB ab. Die Grenze liegt bewusst
# bei der Warnung: der woechentliche CI-Lauf trainiert mit und schlaegt an,
# lange bevor ein Push scheitert.
MAX_MODEL_BYTES = 50 * 1024 * 1024
CELL_W = DEFAULT_CONFIG["cell"]["w"]


class ModelTooLarge(Exception):
    pass


def _unit(X: np.ndarray) -> np.ndarray:
    """Zeilen auf Laenge 1, in place: die Basis hat ~500 MB, jede Kopie
    davon faellt beim Hot-Reload auf dem NUC ins Gewicht."""
    X /= np.linalg.norm(X, axis=1, keepdims=True) + 1e-9
    return X


def quantize(X: np.ndarray) -> np.ndarray:
    """Zellen-Vektoren -> uint8, je Zelle auf 0..255 gespreizt."""
    lo, hi = X.min(axis=1, keepdims=True), X.max(axis=1, keepdims=True)
    return np.rint((X - lo) / (hi - lo + 1e-9) * 255).astype(np.uint8)


def dequantize(Q: np.ndarray) -> np.ndarray:
    """uint8 -> mittelwertfreie Einheitsvektoren (wie prep_cell + Norm)."""
    X = np.empty(Q.shape, np.float32)
    for c in range(0, len(Q), 4096):
        teil = Q[c:c + 4096].astype(np.float32)
        teil -= teil.mean(axis=1, keepdims=True)
        X[c:c + 4096] = _unit(teil)
    return X


def augment(X, y, slots):
    """Shift-Varianten (+-1 px) fuer Ziffern-Zellen in die kNN-Basis:
    dieselbe Ziffer sitzt je Box leicht versetzt — so generalisiert sie
    ueber alle Positionen (der Slot-Fallback matcht dann sauber).
    Reihenfolge: alle Originale, dann je Ziffer links/rechts."""
    n, ziffern = len(X), np.flatnonzero(y != "_")
    out = np.zeros((n + 2 * len(ziffern), X.shape[1]), np.float32)
    out[:n] = X
    for c in range(0, len(ziffern), 4096):
        img = X[ziffern[c:c + 4096]].reshape(-1, X.shape[1] // CELL_W, CELL_W)
        var = np.zeros((len(img), 2, *img.shape[1:]), np.float32)
        var[:, 0, :, :-1] = img[:, :, 1:]
        var[:, 1, :, 1:] = img[:, :, :-1]
        out[n + 2 * c:n + 2 * (c + len(img))] = _unit(var.reshape(-1, X.shape[1]))
    return (out, np.concatenate([y, np.repeat(y[ziffern], 2)]),
            np.concatenate([slots, np.repeat(slots[ziffern], 2)]))


def save(path: Path, X, y, slots, anchor, max_bytes: int = MAX_MODEL_BYTES) -> int:
    """Schreibt die NICHT augmentierte Basis. Ist die Datei groesser als
    max_bytes, bleibt das bisherige Modell liegen und ModelTooLarge fliegt."""
    path = Path(path)
    tmp = path.with_name(path.stem + ".tmp.npz")
    try:
        np.savez_compressed(tmp, cells=quantize(X), y=y,
                            slots=slots.astype(np.uint8), anchor=anchor)
        size = tmp.stat().st_size
        if size > max_bytes:
            raise ModelTooLarge(
                f"Modell waere {size / 2**20:.1f} MiB gross, erlaubt sind "
                f"{max_bytes / 2**20:.0f} MiB (GitHub lehnt ab 100 MiB ab). "
                f"{path.name} bleibt unveraendert. Abhilfe: DEDUP_COS in "
                f"train.py senken und die Accuracy vergleichen.")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return size


def load(path: Path):
    """-> (X, y, slots, anchor), X samt Shift-Varianten als float32."""
    with np.load(path, allow_pickle=False) as m:
        X, y, slots = augment(dequantize(m["cells"]), m["y"],
                              m["slots"].astype(np.int64))
        return X, y, slots, m["anchor"]
