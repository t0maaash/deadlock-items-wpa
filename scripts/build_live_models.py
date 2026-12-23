"""Fáze 4: model šance na výhru jen z rysů dostupných v živém přenosu (čas, net worth a killy týmů).

Plný model WP (crossfit_wpa.py) potřebuje objektivy, mid bosse a rank, které přenos zatím nedává.
Živý poradce tímhle modelem počítá rys `pre_wp` pro kontextový model a ukazuje šanci na výhru.

    python scripts/build_live_models.py

Navíc uloží referenční kontext (medián rysů po 5min úsecích hry). Poradce jím odděluje situační korekci
(kontextový model v této situaci − v typické situaci ve stejné minutě) od obecné síly předmětu.

Výstup: data/models/live_wp.joblib, data/models/ctx_reference.json, výpis přesnosti na odložených zápasech.
"""
from __future__ import annotations

import json
import pathlib
import sys

import duckdb
import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score

FEATS = ["t", "nw_own", "nw_enemy", "kills_own", "kills_enemy"]


def fit_wp() -> tuple[HistGradientBoostingClassifier, float, tuple[np.ndarray, np.ndarray]]:
    """Model šance na výhru, jeho log loss na odložených zápasech a tato testovací data."""
    df = duckdb.sql(f"""
      SELECT match_id, {', '.join(FEATS)}, won FROM 'data/states/train/*.parquet'
      WHERE hash(match_id::VARCHAR || 'livewp') % 100 < 40
    """).df()
    test = (df.match_id.to_numpy() % 5) == 0
    X, y = df[FEATS].to_numpy(np.float32), df.won.to_numpy()
    m = HistGradientBoostingClassifier(max_iter=300, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=500,
                                       random_state=0).fit(X[~test], y[~test])
    p = m.predict_proba(X[test])[:, 1]
    print(f"{len(df):,} stavů; test {test.sum():,}: přesnost {np.mean((p > 0.5) == y[test]):.3f}, "
          f"AUC {roc_auc_score(y[test], p):.3f}, log loss {log_loss(y[test], p):.3f}")
    final = HistGradientBoostingClassifier(max_iter=m.n_iter_, learning_rate=0.05, max_leaf_nodes=31,
                                           min_samples_leaf=500, early_stopping=False, random_state=0).fit(X, y)
    return final, log_loss(y[test], p), (X[test], y[test])


def reference(ref_out: pathlib.Path, **kw) -> None:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import context_model
    ref = context_model.load(duckdb.connect(), 3, **kw)
    cols = list(context_model.CTX)
    med = ref.assign(bucket=(ref.t // 300).clip(upper=11)).groupby("bucket")[cols].median()
    med["t"] = med.index * 300 + 150
    ref_out.write_text(json.dumps({int(b): {c: (None if v != v else float(v)) for c, v in r.items()}
                                   for b, r in med.iterrows()}, indent=0), encoding="utf-8")
    print(f"referenční kontext: {len(med)} úseků z {len(ref):,} nákupů -> {ref_out}")


def main() -> None:
    out = pathlib.Path("data/models")
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump(fit_wp()[0], out / "live_wp.joblib")
    reference(out / "ctx_reference.json")


if __name__ == "__main__":
    main()
