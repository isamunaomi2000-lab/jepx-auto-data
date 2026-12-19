import csv
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

JEPX_DIR = Path("data/jepx/history")
TEPCO_DIR = Path("data/tepco")
OUTPUT_DIR = Path("data/analysis")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

def read_csv(path):
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot decode {path}")

def load_tepco(path):
    lines = read_csv(path).splitlines()
    if len(lines) < 4:
        raise ValueError(f"Invalid TEPCO CSV: {path}")
    metadata = next(csv.reader([lines[1]]))
    published = datetime.strptime(metadata[0] + " " + metadata[1], "%Y%m%d %H:%M:%S")
    published = published.replace(tzinfo=timezone(timedelta(hours=9))).isoformat()
    target_day = metadata[2].strip()
    rows = csv.DictReader(io.StringIO("\n".join(lines[2:])))
    result = {}
    for row in rows:
        day = row["日付(yyyymmdd)"].strip()
        period = int(row["時間コマ(1時～48時)"])
        if day != target_day or not 1 <= period <= 48 or (day, period) in result:
            raise ValueError(f"Invalid TEPCO target or period: {path}")
        row["_source_published_at_jst"] = published
        row["_source_file"] = path.as_posix()
        result[(day, period)] = row
    if len(result) != 48:
        raise ValueError(f"TEPCO CSV does not have 48 periods: {path}")
    return result

def merge_tepco(result, candidates):
    # This comparison is retrospective; it is not an as-of price forecast.
    for key, row in candidates.items():
        previous = result.get(key)
        if previous is None or row["_source_published_at_jst"] > previous["_source_published_at_jst"]:
            result[key] = row

tepco = {}
for path in sorted((TEPCO_DIR / "history").glob("*.csv")):
    try:
        merge_tepco(tepco, load_tepco(path))
    except (ValueError, KeyError):
        print(f"Skipping {path}")

for name in ("today_latest.csv", "tomorrow_latest.csv"):
    path = TEPCO_DIR / name
    if path.exists():
        merge_tepco(tepco, load_tepco(path))

fields = [
    "date", "period", "tokyo_yen_kwh",
    "system_yen_kwh", "demand_30min_kwh",
    "generation_30min_kwh", "wind_solar_30min_kwh",
    "tepco_published_at_jst", "tepco_source_file", "comparison_basis"
]

matched = []
for path in sorted(JEPX_DIR.glob("*.csv")):
    for row in csv.DictReader(io.StringIO(read_csv(path))):
        date = row["date"]
        period = int(row["period"])
        day = date.replace("-", "")
        forecast = tepco.get((day, period))
        if forecast is None:
            continue
        matched.append({
            "date": date,
            "period": period,
            "tokyo_yen_kwh": row["tokyo_yen_kwh"],
            "system_yen_kwh": row["system_yen_kwh"],
            "demand_30min_kwh": forecast["エリア総需要量[30分kWh]"],
            "generation_30min_kwh": forecast["エリア総発電量[30分kWh]"],
            "wind_solar_30min_kwh": forecast["エリア風力・太陽光発電量[30分kWh]"],
            "tepco_published_at_jst": forecast["_source_published_at_jst"],
            "tepco_source_file": forecast["_source_file"],
            "comparison_basis": "retrospective_latest_published_forecast"
        })

output = OUTPUT_DIR / "jepx_tepco_comparison.csv"
with output.open("w", encoding="utf-8-sig", newline="") as file:
    writer = csv.DictWriter(file, fieldnames=fields)
    writer.writeheader()
    writer.writerows(matched)

print(f"Matched {len(matched)} half-hour records")
print(f"Saved {output}")
