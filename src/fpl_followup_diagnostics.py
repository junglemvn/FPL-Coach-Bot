"""Run fixed-setting availability diagnostics and the two 2024/25 development experiments."""

from pathlib import Path

import numpy as np
import pandas as pd
from xgboost import XGBRegressor

from src.boosting_features import encode_boosting_features
from src.data_preparation import MATCH_KEY
from src.fpl_forecast_context import (
    CHANCE_FEATURES,
    REST_FEATURES,
    archived_playing_chances,
    club_rest_features,
)


def run_diagnostics(root):
    root = Path(root)
    D = root / "data/processed/modelling"
    R = root / "data/raw/fpl_availability"
    model_data = pd.read_pickle(D / "fpl_model_data.pkl")
    rows = model_data["development"]
    base = pd.read_pickle(D / "fpl_boosting_features.pkl")
    history = pd.read_pickle(D / "fpl_boosting_history_a_v2.pkl")["rows"]
    status = pd.read_pickle(D / "fpl_boosting_availability_v3.pkl")
    for source in (base["rows"].loc[rows.index], history, status["rows"]):
        pd.testing.assert_frame_equal(rows[MATCH_KEY], source[MATCH_KEY])
    history = history.drop(columns=MATCH_KEY).astype(float)
    avail = status["rows"].drop(columns=MATCH_KEY + ["availability_status"])
    labels = status["rows"].availability_status.fillna("unknown")
    prior = (
        pd.cut(
            rows.recent_minutes_5.astype(float),
            bins=[0, 30, 60, np.inf],
            right=False,
            labels=["0–<30", "30–<60", "60+"],
        )
        .astype("string")
        .fillna("cold start")
    )
    cohort = pd.Series(
        np.where(
            labels.eq("a") & prior.eq("60+"),
            "available, prior 60+",
            np.where(labels.eq("a"), "available, other", "other status"),
        ),
        index=rows.index,
    )
    meta = rows[
        ["split", "season", "position", "GW", "prediction_cutoff", "points"]
    ].assign(status=labels, prior_minutes=prior, cohort=cohort)

    fixtures = pd.read_pickle(root / "data/processed/fpl_eda_tables.pkl")["fixtures"]
    chance = archived_playing_chances(
        rows, status["rows"].availability_status, status["capture_audit"], R
    )
    rest = club_rest_features(rows, fixtures, 24)
    coverage = pd.DataFrame(
        {"chance": chance.iloc[:, 0].notna(), "days": rest.iloc[:, 0].notna()}
    )
    print(
        "COVERAGE\n",
        coverage.join(rows[["season", "GW"]])
        .groupby("season")
        .agg(
            rows=("chance", "size"),
            chance=("chance", "sum"),
            rest=("days", "sum"),
        )
        .to_string(),
        flush=True,
    )
    print(
        "CHANCE BY STATUS\n",
        pd.crosstab(labels, chance.iloc[:, 0].notna()).to_string(),
        flush=True,
    )

    common = dict(
        objective="reg:squarederror",
        tree_method="hist",
        device="cpu",
        gamma=0.0,
        subsample=1.0,
        colsample_bytree=1.0,
    )
    tuned = dict(
        max_depth=3,
        n_estimators=200,
        learning_rate=0.04472025404136437,
        min_child_weight=21,
        reg_alpha=2.1,
        reg_lambda=20.000988833645522,
    )
    fixed = dict(
        max_depth=2,
        n_estimators=400,
        learning_rate=0.04472025404136437,
        min_child_weight=21,
        reg_alpha=0.0,
        reg_lambda=5.0002472084113805,
    )
    seeds = [42, 7, 2026]
    parts = {"history_a": history, "status_tuned": history.join(avail)}
    if chance.notna().groupby(rows.season).sum().iloc[:, 0].gt(0).all():
        parts["status_chance"] = parts["status_tuned"].join(chance)
    if rest.iloc[:, 0].notna().groupby(rows.season).sum().gt(0).all():
        parts["status_rest"] = parts["status_tuned"].join(rest)

    def run_fit(name, seed, x_fit, fit, x_score):
        params = fixed if name == "history_a" else tuned
        model = XGBRegressor(
            **common, **params, random_state=seed, base_score=float(fit.points.mean())
        )
        added = parts[name]
        train_x = x_fit.join(added.loc[x_fit.index])
        score_x = x_score.join(added.loc[x_score.index])
        assert train_x.columns.equals(score_x.columns)
        model.fit(train_x, fit.points)
        return pd.Series(model.predict(score_x), index=x_score.index), model

    def metrics(metadata, predictions, keys):
        tall = predictions.join(metadata).melt(
            id_vars=list(metadata.columns),
            value_vars=predictions.columns,
            var_name="model",
            value_name="prediction",
        )
        error = tall.prediction - tall.points
        tall = tall.assign(error=error, square=error.pow(2), absolute=error.abs())
        stats = tall.groupby([*keys, "model"], sort=False).agg(
            rows=("error", "size"),
            MSE=("square", "mean"),
            MAE=("absolute", "mean"),
            bias=("error", "mean"),
        )
        return stats.assign(RMSE=np.sqrt(stats.pop("MSE")))[["rows", "RMSE", "MAE", "bias"]]

    train = rows.loc[rows.split.eq("train")]
    val = rows.loc[rows.split.eq("validation")]
    fold_season = train.loc[train.season.eq("2023_2024")]
    blocks = np.array_split(np.sort(fold_season.prediction_cutoff.unique()), 3)
    folds = []
    for i, block in enumerate(blocks, 1):
        fit = train.loc[(train.kickoff_time + pd.Timedelta(hours=24)).lt(block[0])]
        score = fold_season.loc[fold_season.prediction_cutoff.isin(block)]
        assert fit.index.intersection(score.index).empty
        x_fit, enc = encode_boosting_features(base["rows"].loc[fit.index])
        x_score = base["predictors"].loc[score.index].copy()
        x_score[enc.get_feature_names_out()] = enc.transform(score[["position"]])
        folds.append((i, fit, score, x_fit, x_score))
    assert pd.Index([idx for _, _, score, _, _ in folds for idx in score.index]).equals(
        fold_season.index
    )
    all_predictions = {}
    for seed in seeds:
        frames = []
        for i, fit, score, x_fit, x_score in folds:
            frame = pd.DataFrame(index=score.index)
            for name in parts if seed == 42 else [n for n in parts if n != "status_rest"]:
                frame[name], _ = run_fit(name, seed, x_fit, fit, x_score)
            frames.append(frame.assign(block=i))
            print("FOLD", seed, i, len(score), flush=True)
        all_predictions[seed] = pd.concat(frames)
    screen = all_predictions[42].drop(columns="block")
    fold_meta = meta.loc[screen.index].assign(block=all_predictions[42].block)
    screen_summary = metrics(fold_meta, screen, [])
    fold_summary = metrics(fold_meta, screen, ["block"])
    healthy_screen = metrics(
        fold_meta.loc[cohort.eq("available, prior 60+")],
        screen.loc[cohort.eq("available, prior 60+")],
        [],
    )
    print("OOF\n", screen_summary.to_string(), flush=True)
    print("OOF blocks\n", fold_summary.RMSE.unstack().to_string(), flush=True)
    latest = screen_summary.loc["status_tuned", "RMSE"]
    qualified = [
        name
        for name in ("status_chance", "status_rest")
        if name in screen and screen_summary.loc[name, "RMSE"] < latest
    ]
    stable_names = [name for name in parts if name != "status_rest"]
    stability = pd.concat(
        [
            metrics(fold_meta, preds.drop(columns="block")[stable_names], ["block"])
            .assign(seed=seed)
            .reset_index()
            for seed, preds in all_predictions.items()
        ],
        ignore_index=True,
    )
    for seed, preds in all_predictions.items():
        pd.testing.assert_index_equal(preds.index, screen.index)
        print(
            "MAX_CHANGE_ONE_SEED",
            seed,
            (preds[stable_names] - screen[stable_names]).abs().max().to_dict(),
            flush=True,
        )

    x_fit, enc = encode_boosting_features(base["rows"].loc[train.index])
    x_score = base["predictors"].loc[val.index].copy()
    x_score[enc.get_feature_names_out()] = enc.transform(val[["position"]])
    validated = pd.DataFrame(index=val.index)
    train_predictions = pd.DataFrame(index=train.index)
    for name in ["history_a", "status_tuned", *qualified]:
        validated[name], model = run_fit(name, 42, x_fit, train, x_score)
        train_predictions[name] = model.predict(x_fit.join(parts[name].loc[x_fit.index]))
    valid_meta = meta.loc[val.index]
    parts_train_val = metrics(
        pd.concat([meta.loc[train.index], valid_meta]),
        pd.concat([train_predictions, validated]),
        ["split"],
    )
    val_summary = metrics(valid_meta, validated, [])
    print("TRAIN VALID\n", parts_train_val.to_string(), flush=True)
    print("VALID ALL\n", val_summary.to_string(), flush=True)
    print(
        "VALID STATUS\n", metrics(valid_meta, validated, ["status"]).to_string(), flush=True
    )
    print(
        "VALID AVAILABLE AND PRIOR MINUTES\n",
        metrics(
            valid_meta.loc[labels.eq("a")], validated.loc[labels.eq("a")], ["prior_minutes"]
        ).to_string(),
        flush=True,
    )
    print("QUALIFIED", qualified, flush=True)
    best = val_summary.loc[
        [name for name in val_summary.index if name != "history_a"], "RMSE"
    ].idxmin()
    results = dict(
        coverage=coverage,
        screen_summary=screen_summary,
        fold_summary=fold_summary,
        healthy_screen=healthy_screen,
        stability=stability,
        trainval=parts_train_val,
        validation=val_summary,
        qualified=qualified,
        selected=best,
        parameters={**common, **tuned, "random_state": 42},
        by_status=metrics(valid_meta, validated, ["status"]),
        by_position=metrics(valid_meta, validated, ["position"]),
        by_week=metrics(valid_meta, validated, ["GW"]),
        by_prior_minutes=metrics(valid_meta, validated, ["prior_minutes"]),
        by_cohort=metrics(valid_meta, validated, ["cohort"]),
        by_available_prior=metrics(
            valid_meta.loc[labels.eq("a")], validated.loc[labels.eq("a")], ["prior_minutes"]
        ),
        extra_features=parts[best].columns.tolist(),
    )
    pd.to_pickle(results, D / "fpl_availability_diagnostics.pkl")
    return results


if __name__ == "__main__":
    run_diagnostics(Path.cwd())
