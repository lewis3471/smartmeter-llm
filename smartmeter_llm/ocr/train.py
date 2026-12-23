#!/usr/bin/env python3
"""Trainiert den lokalen Ziffern-Leser aus samples/ (Gemini-Labels).

Klassifikator: k-Nearest-Neighbor (Kosinus) auf normalisierten Digit-Zellen.
Bei fester Kamera und 7-Segment-LCD reicht das (>99% Zellen-Accuracy) und
laeuft in Millisekunden. Ausgabe: scripts/ocr/model_v2.npz + Accuracy-Report.

Nutzung: .venv/bin/python scripts/ocr/train.py [samples-dir]
Regelmaessig neu trainieren, wenn neue Samples da sind — insbesondere nach
Disagreements (samples/disagreements/) im Hybrid-Betrieb.
"""

import json
import sys
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from extractor import Extractor, labels_for, minus_ratio, prep_cell  # noqa: E402
from local_reader import FALLBACK_MARGIN  # noqa: E402
from model_io import (MODEL_NAME, ModelTooLarge, augment, dequantize,  # noqa: E402
                      quantize, save)

MODEL_FILE = Path(__file__).with_name(MODEL_NAME)
FAILS_DIR = Path(__file__).with_name("train_fails")


def load_samples(root: Path) -> list[tuple[Path, dict]]:
    out = []
    for jf in sorted(root.glob("*/*.json")):
        if jf.parent.name == "quarantine":  # aussortierte Labels, nie trainieren
            continue
        img = jf.with_suffix(".jpg")
        if not img.exists():
            continue
        data = json.loads(jf.read_text())
        if "kwh" not in data:  # z.B. disagreements/ hat anderes Format
            continue
        out.append((img, data))
    return out


KWH_MAX = 99_999  # Anzeige: fuehrende 0 + fuenf Stellen (036291)


def day_of(img: Path) -> str:
    """auto/ und seg/ tragen das Datum im Dateinamen (20260923_081642),
    die Tagesordner nur die Uhrzeit (20260923/081642). Frueher stand hier
    fuer alle name[:8] — bei Tagesordnern "081642.j", also eine eigene
    Gruppe pro Bild: deren Labels wurden nie gegen den Tag geprueft."""
    return img.name[:8] if img.name[:8].isdigit() else img.parent.name[:8]


def clean(samples):
    """Offensichtliche Fehl-Labels raus: kWh-Ausreisser gegen den TAGES-
    Median (der Zaehler laeuft ueber die Korpus-Lebensdauer weiter — ein
    globaler Median wuerde die neuesten Samples verwerfen). Sechsstellige
    kWh vorher und unabhaengig davon: an Tagen, an denen Gemini fast nur
    die Nachkomma-Signatur las (358914 statt 35891), ist der Median selbst
    sechsstellig und haelt die falschen Labels statt der richtigen."""
    n = len(samples)
    samples = [s for s in samples if s[1]["kwh"] <= KWH_MAX]
    by_day = {}
    for s in samples:
        by_day.setdefault(day_of(s[0]), []).append(s[1]["kwh"])
    day_med = {d: sorted(v)[len(v) // 2] for d, v in by_day.items()}
    good = [s for s in samples
            if abs(s[1]["kwh"] - day_med[day_of(s[0])]) <= 10
            and abs(s[1].get("w", 0)) <= 20000]
    return good, n - len(good)


_ex = None  # Extractor je Worker-Prozess


def _worker_init(cfg, anchor):
    global _ex
    cv2.setNumThreads(1)  # sonst konkurrieren die Prozesse um dieselben Kerne
    _ex = Extractor(cfg)
    _ex._anchor_ref = anchor


def _zellen(sample):
    """Ein Bild -> [(Vektor, Label, Slot)], None = Label nicht abbildbar."""
    img_path, reading = sample
    lbl = labels_for(reading)
    if lbl is None:
        return None
    kwh_cells, w_cells = _ex.cells(cv2.imread(str(img_path)))
    # Label-Audit: widerspricht die Minus-Geometrie dem (Gemini-)Label
    # der W-Zeile, ist das Vorzeichen im Label vermutlich falsch ->
    # W-Zeile dieses Samples nicht ins Training (kWh-Zeile bleibt)
    w_labels = lbl[1]
    for cell, label in zip(w_cells, w_labels):
        r = minus_ratio(cell)
        if (label == "_" and r > 0.75) or (label == "-" and r < 0.3):
            w_labels = []
            break
    return [(prep_cell(cell), label, slot) for slot, (cell, label) in
            enumerate(zip(kwh_cells + w_cells, lbl[0] + w_labels))]


def collect(ex, subset):
    """Zellen aller Bilder, in der Reihenfolge von subset, auf alle Kerne
    verteilt."""
    with Pool(initializer=_worker_init, initargs=(ex.cfg, ex._anchor_ref)) as pool:
        zellen = [z for bild in pool.imap(_zellen, subset, chunksize=16)
                  if bild for z in bild]
    X = np.array([z[0] for z in zellen], np.float32)
    X /= np.linalg.norm(X, axis=1, keepdims=True) + 1e-9
    return X, np.array([z[1] for z in zellen]), np.array([z[2] for z in zellen])


DEDUP_COS = 0.99


def dedup(X, y, slots, thr=DEDUP_COS):
    """Beinahe-Duplikate raus: je (Slot, Label) faellt eine Zelle weg, wenn
    eine bereits behaltene derselben Klasse Kosinus >= thr hat.

    Bei fester Kamera ist fast jede Zelle eine Kopie derselben Ziffer
    (Slot 0 ist immer eine 3). Ungedeckelt wuchs das Modell bis zum
    23.09.2026 auf 262k Zellen: 153 MB model.npz (GitHub nimmt max.
    100 MB) und ~670 MB RAM im Add-on. Gemessen am Holdout 15.-23.09.:
    0.99 haelt die Accuracy (0.9891 vs 0.9892 ungedeckelt, gleiche
    Konfidenz-Verteilung) bei 44 % der Basis; 0.985 kippte beim Split
    01.09. auf 0.929, gleichmaessiges Ausduennen kostete 1-2 Punkte."""
    keep = []
    for key in sorted(set(zip(slots.tolist(), y.tolist()))):
        idx = np.flatnonzero((slots == key[0]) & (y == key[1]))[::-1]  # neueste zuerst
        kept = np.empty((0, X.shape[1]), X.dtype)
        for c in range(0, len(idx), 256):
            chunk = idx[c:c + 256]
            V = X[chunk]
            frei = ((V @ kept.T).max(axis=1) < thr if len(kept)
                    else np.ones(len(chunk), bool))
            sel = []
            for j in np.flatnonzero(frei):
                if not sel or (V[sel] @ V[j]).max() < thr:
                    sel.append(j)
            kept = np.vstack([kept, V[sel]])
            keep.extend(chunk[sel].tolist())
    keep = np.sort(np.array(keep, dtype=int))
    return X[keep], y[keep], slots[keep]


def predict(Xtr, ytr, str_, X, slots, k=3, chunk=256):
    """Wie LocalReader._predict: Beispiele aus demselben roten Kasten zuerst.
    Ziffern, die dort nie vorkamen, fallen auf die anderen Kaesten zurueck —
    aber nur, wenn die um FALLBACK_MARGIN besser passen (Begruendung dort).

    Je Kasten in Bloecken: bis Dezember 2026 kopierte jede einzelne Zelle
    die halbe Basis, das dauerte laenger als das ganze uebrige Training und
    trieb den CI-Lauf ins 20-min-Limit."""
    pred, conf = np.empty(len(X), ytr.dtype), np.empty(len(X))
    for slot in np.unique(slots):
        own = np.flatnonzero(str_ == slot)
        fb = np.flatnonzero((str_ != slot) & ~np.isin(ytr, np.unique(ytr[own])))
        Xown, Xfb, idx_all = Xtr[own], Xtr[fb], np.concatenate([own, fb])
        frage = np.flatnonzero(slots == slot)
        for c in range(0, len(frage), chunk):
            zeilen = frage[c:c + chunk]
            So, Sf = X[zeilen] @ Xown.T, X[zeilen] @ Xfb.T
            for z, so, sf in zip(zeilen, So, Sf):
                if len(fb) and (not len(own) or sf.max() > so.max() + FALLBACK_MARGIN):
                    idx, scores = idx_all, np.concatenate([so, sf])
                else:
                    idx, scores = own, so
                kk = min(k, len(scores))
                row = np.argpartition(-scores, kk - 1)[:kk]
                vals, cnt = np.unique(ytr[idx[row]], return_counts=True)
                pred[z], conf[z] = vals[cnt.argmax()], scores[row].mean()
    return pred, conf


def main():
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("samples")
    samples, dropped = clean(load_samples(root))
    print(f"{len(samples)} Samples ({dropped} als Fehl-Label verworfen)")
    if len(samples) < 20:
        sys.exit("zu wenig Daten")

    ex = Extractor()
    ref = cv2.imread(str(samples[0][0]), cv2.IMREAD_GRAYSCALE)
    ex.set_anchor_reference(ref)

    # Zeitlicher Split: letzte 25% als Holdout
    cut = int(len(samples) * 0.75)
    Xtr0, ytr0, str0 = collect(ex, samples[:cut])
    Xte, yte, ste = collect(ex, samples[cut:])
    entdoppelt = dedup(Xtr0, ytr0, str0)
    print(f"Dedup (Kosinus {DEDUP_COS}): {len(ytr0)} -> "
          f"{len(entdoppelt[1])} Zellen im Training")
    # Durch dieselbe uint8-Rundung wie die Modelldatei: das Gate misst, was
    # ausgeliefert wird
    Xtr, ytr, str_ = augment(dequantize(quantize(entdoppelt[0])), *entdoppelt[1:])
    print(f"Digit-Zellen: {len(ytr)} Training (mit Shift-Augmentierung), "
          f"{len(yte)} Test")
    print("Klassen:", dict(sorted(Counter(ytr).items())))

    pred, conf = predict(Xtr, ytr, str_, Xte, ste)
    acc = (pred == yte).mean()
    print(f"\nZellen-Accuracy (Holdout): {acc:.4f}  "
          f"(Conf min/median: {conf.min():.2f}/{np.median(conf):.2f})")

    FAILS_DIR.mkdir(exist_ok=True)
    if len(yte) % 11 == 0:  # kWh-only manual labels have six cells
        n_img = len(yte) // 11
        pv, tv = pred.reshape(n_img, 11), yte.reshape(n_img, 11)
        ok = int((pv == tv).all(axis=1).sum())
        for i, (img_path, _) in enumerate(samples[cut:cut + n_img]):
            if not (pv[i] == tv[i]).all():
                cv2.imwrite(str(FAILS_DIR / img_path.name), cv2.imread(str(img_path)))
                print(f"  FAIL {img_path.name}: {''.join(pv[i][:6])}|{''.join(pv[i][6:])}"
                      f" vs {''.join(tv[i][:6])}|{''.join(tv[i][6:])}")
        print(f"End-to-End (beide Zeilen exakt): {ok}/{n_img}")
    else:
        print("End-to-End: übersprungen (kWh-only Labels im Holdout)")

    # Finales Modell: ALLE Daten (Training+Holdout, entdoppelt) als kNN-Basis;
    # die Shift-Varianten erzeugt der Leser beim Laden
    Xall, yall, sall = dedup(np.concatenate([Xtr0, Xte]),
                             np.concatenate([ytr0, yte]),
                             np.concatenate([str0, ste]))
    try:
        size = save(MODEL_FILE, Xall, yall, sall, ex._anchor_ref)
    except ModelTooLarge as e:
        sys.exit(f"FEHLER: {e}")
    print(f"Modell ({len(yall)} Zellen, {size / 2**20:.1f} MiB) -> {MODEL_FILE}")


if __name__ == "__main__":
    main()
