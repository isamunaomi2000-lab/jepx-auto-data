"""Separate pre-auction and post-auction TEPCO-adjusted trial forecasts."""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
PERIODS = set(range(1, 49))


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        f.write(content)
    try:
        if temporary.read_bytes() != content:
            raise ValueError("temporary readback differs")
        temporary.replace(path)
        if path.read_bytes() != content:
            raise ValueError("saved readback differs")
    finally:
        temporary.unlink(missing_ok=True)


def finite(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non-finite value")
    return value


def predict(now, evening=False, root=Path(".")):
    target = now.date() + timedelta(days=1)
    date_str = target.isoformat()
    compact = target.strftime("%Y%m%d")
    base_file = root / "data/predictions" / f"{date_str}.csv"
    tepco_file = root / "data/tepco/tomorrow_latest.csv"
    output_dir = root / ("data/tepco/predictions_evening" if evening else "data/predictions_tepco")
    status_file = output_dir / "status" / f"{date_str}.json"
    record = {
        "target_date": date_str, "as_of_jst": now.isoformat(),
        "mode": "post_auction_supplement" if evening else "pre_auction",
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "baseline": str(base_file.relative_to(root)),
        "source": str(tepco_file.relative_to(root)),
    }

    def finish(status, reason, **extra):
        record.update(status=status, reason=reason, **extra)
        atomic_write(status_file, (json.dumps(record, ensure_ascii=False, indent=2,
                                             allow_nan=False) + "\n").encode("utf-8"))
        print(json.dumps(record, ensure_ascii=False))
        return record

    try:
        if evening and now.hour < 18:
            return {"status": "not_applicable", "reason": "before evening collection"}
        if not base_file.exists():
            raise ValueError("missing base forecast")
        base_raw = base_file.read_bytes()
        base = {}
        for row in csv.DictReader(io.StringIO(base_raw.decode("utf-8-sig"))):
            period = int(row["period"])
            if row["target_date"] != date_str or period not in PERIODS or period in base:
                raise ValueError("invalid or duplicate baseline period/target")
            base[period] = finite(row["predicted_tokyo_yen_kwh"])
        if set(base) != PERIODS:
            raise ValueError("baseline requires 48 distinct periods")
        record["baseline_sha256"] = hashlib.sha256(base_raw).hexdigest()
        # The latest file is intentionally retained when the next day is unpublished.
        # Use the collector's dated record, not the existence of the old CSV.
        status_path = root / "data/tepco/download_status.json"
        collection = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
        source_status = collection.get("tomorrow", {})
        same_target = source_status.get("date") == date_str
        record["collection_run_id"] = collection.get("_execution", {}).get("context", {}).get("run_id")
        record["collection_status"] = source_status.get("status") if same_target else "not_current"
        if same_target and source_status.get("status") in ("stopped", "error"):
            raise ValueError("collection recorded " + source_status["status"])
        if not evening and now.hour >= 10:
            return finish("deferred", "No pre-auction output after 10:00 JST; use evening collection")
        if not same_target or source_status.get("status") != "ok":
            if not evening:
                return finish("not_published" if same_target and source_status.get("status") == "not_published"
                              else "awaiting_target_input", "No validated target-day CSV; preserve baseline")
            raise ValueError("evening target-day CSV has not been validated")
        downloaded_at = datetime.fromisoformat(source_status["downloaded_at_jst"])
        if downloaded_at > now or downloaded_at.date() != now.date():
            raise ValueError("collection timestamp outside current as-of date")
        if evening and any(isinstance(item, dict) and item.get("status") == "stopped" for item in collection.values()):
            raise ValueError("collection stopped; no evening supplement")
        if evening and (not record["run_id"] or not record["run_attempt"] or downloaded_at.hour < 18 or
                        record["collection_run_id"] != record["run_id"] or
                        collection["_execution"]["context"]["run_attempt"] != record["run_attempt"]):
            raise ValueError("evening input not from current evening collection")
        raw = tepco_file.read_bytes()
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = raw.decode("cp932")
        rows = list(csv.reader(io.StringIO(decoded)))
        if len(rows) != 51 or rows[1][2] != compact:
            raise ValueError("TEPCO CSV target or row count differs")
        published = datetime.strptime(rows[1][0] + " " + rows[1][1], "%Y%m%d %H:%M:%S").replace(tzinfo=JST)
        if published > downloaded_at or published.date() != now.date():
            raise ValueError("TEPCO publication timestamp outside validated collection")
        tepco = {}
        for row in csv.DictReader(io.StringIO("\n".join(decoded.splitlines()[2:]))):
            period = int(row["時間コマ(1時～48時)"])
            if row["日付(yyyymmdd)"].strip() != compact or period not in PERIODS or period in tepco:
                raise ValueError("invalid or duplicate TEPCO period/target")
            values = tuple(finite(row[key]) for key in ("エリア総需要量[30分kWh]",
                         "エリア総発電量[30分kWh]", "エリア風力・太陽光発電量[30分kWh]"))
            if values[0] <= 0 or min(values[1:]) < 0:
                raise ValueError("invalid TEPCO quantities")
            tepco[period] = values
        if set(tepco) != PERIODS or source_status.get("period_count") != 48:
            raise ValueError("TEPCO requires 48 distinct validated periods")
        avg_demand = sum(x[0] for x in tepco.values()) / 48
        avg_renewables = sum(x[2] for x in tepco.values()) / 48
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(["target_date", "period", "baseline_yen_kwh", "tepco_adjusted_yen_kwh",
                         "demand_30min_kwh", "generation_30min_kwh", "wind_solar_30min_kwh", "method"])
        for period in sorted(PERIODS):
            demand, generation, renewables = tepco[period]
            adjustment = .10 * (demand / avg_demand - 1) - .05 * (renewables / avg_renewables - 1 if avg_renewables else 0)
            writer.writerow([date_str, period, round(base[period], 2),
                             round(max(0, base[period] * (1 + adjustment)), 2),
                             demand, generation, renewables,
                             "tepco_post_auction_trial" if evening else "tepco_trial_relative_adjustment"])
        output_file = output_dir / f"{date_str}.csv"
        content = buffer.getvalue().encode("utf-8-sig")
        atomic_write(output_file, content)
        saved = list(csv.DictReader(io.StringIO(output_file.read_text(encoding="utf-8-sig"))))
        if len(saved) != 48 or {int(row["period"]) for row in saved} != PERIODS:
            raise ValueError("output period readback failed")
        return finish("ok", "48 periods verified", period_count=48,
                      source_published_at_jst=published.isoformat(), source_downloaded_at_jst=downloaded_at.isoformat(),
                      source_sha256=hashlib.sha256(raw).hexdigest(), output=str(output_file.relative_to(root)),
                      output_sha256=hashlib.sha256(content).hexdigest())
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        finish("error", str(error))
        raise SystemExit(1) from error


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evening", action="store_true")
    args = parser.parse_args()
    predict(datetime.now(JST), evening=args.evening)
