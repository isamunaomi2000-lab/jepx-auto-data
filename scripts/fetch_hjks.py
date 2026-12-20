"""Download the public HJKS CSV and select outages overlapping report dates."""
import argparse
import time
import os
import subprocess
import re
import tempfile
from tempfile import TemporaryDirectory
import csv
import io
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener
from urllib.error import HTTPError

JST = timezone(timedelta(hours=9), "JST")
STOP_HTTP_CODES = {401, 403, 429}


def stopped_http_code(error):
    if isinstance(error, HTTPError):
        return error.code if error.code in STOP_HTTP_CODES else None
    if isinstance(error, subprocess.CalledProcessError):
        stderr = error.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        match = re.search(r"requested URL returned error:\s*(\d{3})", stderr, re.IGNORECASE)
        if match and int(match.group(1)) in STOP_HTTP_CODES:
            return int(match.group(1))
    return None

SOURCE = "https://hjks.jepx.or.jp/hjks/outages"
COLUMNS = {
    "area": "エリア", "station_code": "発電所コード", "station": "発電所名",
    "unit": "ユニット名", "capacity_kw": "認可出力", "category": "停止区分",
    "reason_type": "種別", "reduction_kw": "低下量", "starts_at": "停止日時",
    "recovery_outlook": "復旧見通し", "scheduled_recovery": "復旧予定日",
    "updated_at": "最終更新日時",
}


class DownloadForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.fields = {}
        self.in_form = False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "form":
            action = attrs.get("action", "")
            self.in_form = attrs.get("method") == "post" and action.split(";")[0] == "outages"
            if self.in_form:
                self.action = action
        elif tag == "input" and self.in_form and attrs.get("name"):
            if attrs.get("type") in {"hidden", "text"}:
                self.fields[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


def export_request(page):
    form = DownloadForm()
    form.feed(page.decode("utf-8"))
    if not form.action or not {"csv", "_csrf"}.issubset(form.fields):
        raise ValueError("HJKS public CSV form is missing expected fields")
    url = urljoin(SOURCE, form.action)
    if urlsplit(url).hostname != urlsplit(SOURCE).hostname:
        raise ValueError("unexpected HJKS CSV download host")
    return url, urlencode({**form.fields, "csv": "csv"}).encode()


def download():
    if os.name == "nt":
        # Use Windows' native HTTPS client and trust store on the Windows runner.
        curl = str(Path(os.environ["SystemRoot"]) / "System32" / "curl.exe")
        options = [curl, "--fail", "--silent", "--show-error", "--max-time", "35"]
        with TemporaryDirectory() as directory:
            cookies = str(Path(directory) / "cookies")
            page = subprocess.run(
                [*options, "--cookie-jar", cookies, SOURCE], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout
            url, body = export_request(page)
            raw = subprocess.run(
                [*options, "--cookie", cookies, "--referer", SOURCE,
                 "--header", "Content-Type: application/x-www-form-urlencoded",
                 "--data-binary", "@-", url],
                input=body, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout
        return raw.decode("cp932")

    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    with opener.open(SOURCE, timeout=25) as response:
        url, body = export_request(response.read())
    request = Request(url, data=body, headers={"Referer": SOURCE})
    with opener.open(request, timeout=35) as response:
        if response.headers.get_content_type() != "text/csv":
            raise ValueError("HJKS public download did not return a CSV")
        return response.read().decode("cp932")


def calendar_date(value):
    return date.fromisoformat(value.strip()[:10].replace("/", "-"))


def collect(now, content):
    reader = csv.DictReader(io.StringIO(content))
    if not set(COLUMNS.values()).issubset(reader.fieldnames or []):
        raise ValueError("HJKS official CSV has an unexpected header")
    target_days = (now.date(), now.date() + timedelta(days=1))
    days = {day: [] for day in target_days}
    source_rows = 0
    for raw in reader:
        source_rows += 1
        row = {key: raw[column].strip() for key, column in COLUMNS.items()}
        starts = calendar_date(row["starts_at"])
        recovery = calendar_date(row["scheduled_recovery"]) if row["scheduled_recovery"] else None
        for day in target_days:
            if starts > day or (recovery and recovery < day):
                continue
            if starts < day and recovery is None:
                # The source gives no end date. Keep these out of the dated
                # counts because an older record alone does not prove an outage.
                continue
            days[day].append(row)
    if not source_rows:
        raise ValueError("HJKS official CSV returned no records")

    summaries = {}
    for day, entries in days.items():
        by_category = Counter(row["category"] for row in entries)
        priority = sorted(entries, key=lambda row: int(row["reduction_kw"] or row["capacity_kw"] or 0),
                          reverse=True)
        summaries[day.isoformat()] = {
            "matching_records": len(entries),
            "by_category": dict(by_category),
            "largest_disclosed_records": priority[:10],
        }
    return {
        "status": "ok", "source": SOURCE, "retrieved_at": now.isoformat(),
        "source_rows": source_rows,
        "filter": "starts on date or overlaps dated scheduled recovery; undated older records excluded",
        "dates": summaries,
    }



def write_json_verified(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if json.loads(temporary.read_text(encoding="utf-8")) != value:
            raise ValueError("temporary JSON readback mismatch")
        temporary.replace(path)
        if json.loads(path.read_text(encoding="utf-8")) != value:
            raise ValueError("saved JSON readback mismatch")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def error_details(error):
    code = stopped_http_code(error)
    details = {"error_type": type(error).__name__}
    if code is not None:
        details.update(kind="access_stopped", http_status=code, stop=True)
    elif isinstance(error, subprocess.CalledProcessError):
        details["curl_exit_code"] = error.returncode
        details["kind"] = {35: "tls_handshake_error", 60: "certificate_validation_error"}.get(
            error.returncode, "curl_error")
        details["stop"] = error.returncode in {35, 60}
    else:
        details.update(kind="download_or_validation_error", stop=False)
    if isinstance(error, subprocess.CalledProcessError):
        stderr = error.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        # Only curl's diagnostic, never the command, cookie jar or response body.
        details["diagnostic"] = stderr.strip()[:2000]
    else:
        details["diagnostic"] = str(error)[:1000]
    return details


def save_attempts(attempts):
    write_json_verified(Path("data/hjks/download_status.json"), {
        "source": SOURCE,
        "target_date": datetime.now(JST).date().isoformat(),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "attempts": attempts,
        "status": attempts[-1]["status"],
    })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, help="Official CSV downloaded in a browser")
    args = parser.parse_args()
    attempts = []
    for attempt in range(1, 12):
        started = datetime.now(JST).isoformat()
        print(f"{datetime.now(JST).isoformat()} HJKS attempt {attempt}/11", flush=True)
        try:
            content = args.csv.read_bytes().decode("cp932") if args.csv else download()
            result = collect(datetime.now(JST), content)
            attempts.append({"attempt": attempt, "started_at_jst": started,
                             "completed_at_jst": datetime.now(JST).isoformat(),
                             "status": "ok", "source_rows": result["source_rows"]})
            save_attempts(attempts)
            break
        except Exception as error:
            details = error_details(error)
            attempts.append({"attempt": attempt, "started_at_jst": started,
                             "completed_at_jst": datetime.now(JST).isoformat(),
                             "status": "stopped" if details["stop"] else "failed",
                             **details})
            save_attempts(attempts)
            print("HJKS failure: " + json.dumps(details, ensure_ascii=False), flush=True)
            if details["stop"] or args.csv or attempt == 11:
                raise
            time.sleep(300)
    output = Path("data/hjks/latest.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json_verified(output, result)
    print(f'HJKS CSV verified: {result["source_rows"]} source records')
    for day, stats in result["dates"].items():
        print(day, stats["matching_records"], stats["by_category"])
