#!/usr/bin/env python3
"""
make_scorecard.py — nightly "you vs your neighbours" + GMN live verification scorecard.

Compares this station's last-night meteor count against how many meteors nearby GMN
stations triangulated, and directly verifies whether this station's captures and solved
orbits are live on globalmeteornetwork.org (weblog directory + yesterday/monthly
trajectory summaries). Writes scorecard.json for rms_web.py to render.

Standard library only; no hardcoded coordinates or paths.
"""
import datetime
import glob
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "rms-scorecard/1.1 (+https://github.com/GlassOnTin/rms-web)"}
TRAJ_YESTERDAY_URL = "https://globalmeteornetwork.org/data/traj_summary_data/daily/traj_summary_yesterday.txt"
TRAJ_MONTHLY_TMPL = "https://globalmeteornetwork.org/data/traj_summary_data/monthly/traj_summary_monthly_{ym}.txt"
WEBLOG_TMPL = "https://globalmeteornetwork.org/weblog/{country}/{code}/"
RADIUS_KM = 120.0
RECENT_TRAJ_LIMIT = 15


def _rms_cfg(key, default=None):
    """Read a key (stationID/latitude/longitude/data_dir) from the RMS .config so the
    scorecard tracks the live station identity. Env vars override; RMS_CONFIG sets the path."""
    default_cfg = os.path.join(os.environ.get("RMS_SOURCE", "~/source/RMS"), ".config")
    path = os.path.expanduser(os.environ.get("RMS_CONFIG") or default_cfg)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.split(";", 1)[0]
                if line.strip().startswith(key + ":"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return default


def load_station_config():
    """Resolve station code, coordinates, and RMS data_dir from env / .config."""
    data_dir = os.path.expanduser(os.environ.get("RMS_DATA") or _rms_cfg("data_dir") or "~/RMS_data")
    code = os.environ.get("STATION_CODE") or _rms_cfg("stationID") or "XX0001"
    lat_s = os.environ.get("STATION_LAT") or _rms_cfg("latitude")
    lon_s = os.environ.get("STATION_LON") or _rms_cfg("longitude")
    if lat_s is None or lon_s is None:
        raise RuntimeError(
            "Station position unknown: set STATION_LAT/STATION_LON, or point "
            "RMS_CONFIG at your RMS .config (latitude/longitude)."
        )
    return {
        "data_dir": data_dir,
        "station_code": code,
        "lat": float(lat_s),
        "lon": float(lon_s),
    }


def hav(a, b, c, d):
    r_km = 6371.0
    p = math.radians
    x = math.sin(p(c - a) / 2) ** 2 + math.cos(p(a)) * math.cos(p(c)) * math.sin(p(d - b) / 2) ** 2
    return 2.0 * r_km * math.asin(math.sqrt(x))


def load_nearby_stations(csv_path, mlat, mlon, radius_km=RADIUS_KM):
    """Return `{code: dist_km}` for stations within `radius_km` in uk_stations.csv."""
    near = {}
    with open(csv_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                code, la, lo = line.split(",")
                d = hav(mlat, mlon, float(la), float(lo))
                if d <= radius_km:
                    near[code.strip()] = d
            except Exception:
                pass
    return near


def read_local_latest_night(data_dir, station_code):
    """Return `(our_count, our_date, our_dir)` from the latest processed archive dir."""
    our_count = None
    our_dir = None
    our_date = None
    adirs = sorted(glob.glob(os.path.join(data_dir, "ArchivedFiles", station_code + "_*")), reverse=True)
    adirs = [d for d in adirs if os.path.isdir(d)]
    if adirs:
        our_dir = os.path.basename(adirs[0])
        ftps = [f for f in glob.glob(os.path.join(adirs[0], "FTPdetectinfo_*.txt"))
                if "unfiltered" not in f and "_backup_" not in f]
        if ftps:
            with open(ftps[0], encoding="utf-8", errors="replace") as fh:
                m = re.search(r"Meteor Count\s*=\s*(\d+)", fh.read(500))
                if m:
                    our_count = int(m.group(1))
        dm = re.search(r"_(\d{4})(\d{2})(\d{2})_", our_dir)
        if dm:
            our_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
    return our_count, our_date, our_dir


def parse_weblog_nights(html_text, station_code):
    """Extract sorted `STATION_YYYYMMDD_HHMMSS_..._detected` dirs from GMN weblog HTML."""
    rx = re.compile(rf'href="({re.escape(station_code)}_(\d{{8}})_\d{{6}}_[^"/]+?_detected)/"')
    nights = sorted(set(m.group(1) for m in rx.finditer(html_text or "")))
    if not nights:
        return [], None, None
    latest_dir = nights[-1][:-len("_detected")]
    dm = re.search(r"_(\d{4})(\d{2})(\d{2})_", latest_dir)
    latest_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}" if dm else None
    return nights, latest_dir, latest_date


def check_gmn_weblog(station_code, our_dir=None, timeout=15, opener=urllib.request.urlopen):
    """Check whether `station_code` has a live GMN weblog index and return status metadata."""
    country = station_code[:2] if len(station_code) >= 2 else "XX"
    url = WEBLOG_TMPL.format(country=country, code=station_code)
    checked = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = dict(UA)
    headers["Accept-Encoding"] = "gzip"
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
            if "gzip" in (resp.headers.get("Content-Encoding", "") or "").lower():
                raw = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
            body = raw.decode("utf-8", errors="replace")
        nights, latest_dir, latest_date = parse_weblog_nights(body, station_code)
        return {
            "url": url,
            "http_status": int(status),
            "live": int(status) == 200,
            "nights": len(nights),
            "latest_dir": latest_dir,
            "latest_date": latest_date,
            "matches_local": bool(our_dir and latest_dir == our_dir),
            "error": None,
            "checked_utc": checked,
        }
    except urllib.error.HTTPError as e:
        return {
            "url": url,
            "http_status": int(e.code),
            "live": False,
            "nights": 0,
            "latest_dir": None,
            "latest_date": None,
            "matches_local": False,
            "error": f"HTTP {e.code}",
            "checked_utc": checked,
        }
    except Exception as e:
        return {
            "url": url,
            "http_status": None,
            "live": None,
            "nights": None,
            "latest_dir": None,
            "latest_date": None,
            "matches_local": False,
            "error": str(e),
            "checked_utc": checked,
        }


def _iter_response_lines(resp, chunk_size=65536):
    """Yield decoded text lines from an HTTP response, streaming gzip chunks in O(1) RAM."""
    is_gz = "gzip" in ((getattr(resp, "headers", None) or {}).get("Content-Encoding", "") or "").lower()
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS) if is_gz else None
    buf = ""
    while True:
        chunk = resp.read(chunk_size)
        if not chunk:
            break
        if dec is not None:
            chunk = dec.decompress(chunk)
        buf += chunk.decode("utf-8", errors="replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            yield line.strip("\r")
    if dec is not None:
        tail = dec.flush()
        if tail:
            buf += tail.decode("utf-8", errors="replace")
    if buf:
        yield buf.strip("\r")


def _station_set_from_field(stations_str):
    return {tok.strip() for tok in stations_str.split(",") if tok.strip()}


def parse_traj_header_indices(header_line):
    """Map column indices from `# Unique trajectory; ...` header line."""
    cols = [c.strip() for c in header_line.lstrip("#").split(";")]
    idx = {
        "uid": 0,
        "utc": 2,
        "iau_no": 3,
        "iau_code": 4,
        "peak_mag": 76,
        "num_stat": 84,
        "stations": max(0, len(cols) - 1),
    }
    for i, name in enumerate(cols):
        low = name.lower()
        if name == "Unique trajectory":
            idx["uid"] = i
        elif name == "Beginning" and i >= 2:
            idx["utc"] = i
        elif name == "IAU" and i == 3:
            idx["iau_no"] = i
        elif name == "IAU" and i == 4:
            idx["iau_code"] = i
        elif name == "Peak":
            idx["peak_mag"] = i
        elif "num" in low:
            idx["num_stat"] = i
        elif "participating" in low or low == "stations":
            idx["stations"] = i
    return idx


def parse_traj_row(line, idx):
    """Parse a semicolon-delimited GMN trajectory row into a compact dict."""
    parts = [p.strip() for p in line.split(";")]
    st_idx = min(idx["stations"], len(parts) - 1) if parts else 0
    stations_str = parts[st_idx] if st_idx < len(parts) else ""
    iau_no = parts[idx["iau_no"]] if idx["iau_no"] < len(parts) else ""
    iau_code = parts[idx["iau_code"]] if idx["iau_code"] < len(parts) else ""
    shower = f"{iau_code}" if iau_code and iau_code != "..." else "spo"
    if iau_no and iau_no != "-1" and shower != "spo":
        shower = f"{iau_no} {shower}"
    utc_val = parts[idx["utc"]] if idx["utc"] < len(parts) else ""
    num_s = parts[idx["num_stat"]] if idx["num_stat"] < len(parts) else ""
    try:
        n_stat = int(num_s)
    except ValueError:
        n_stat = len(_station_set_from_field(stations_str))
    return {
        "uid": parts[idx["uid"]] if idx["uid"] < len(parts) else "",
        "utc": utc_val[:22],
        "shower": shower,
        "abs_mag": parts[idx["peak_mag"]] if idx["peak_mag"] < len(parts) else "",
        "num_stat": n_stat,
        "stations": stations_str,
    }


def scan_traj_lines(lines, station_code, near_set=None, recent_limit=RECENT_TRAJ_LIMIT):
    """Scan lines from a GMN trajectory summary file once, extracting:
    - `total_global`, `counts`, `hit100`, `hit50` (when `near_set` is supplied)
    - `our_count`, `our_recent` (up to `recent_limit` newest matches for `station_code`)
    - `generated_utc` from header comment if present."""
    near_set = near_set or {}
    counts = {c: 0 for c in near_set}
    total_global = 0
    hit100 = 0
    hit50 = 0
    our_count = 0
    our_recent = []
    generated_utc = None
    col_idx = None
    station_rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(station_code)}(?![A-Za-z0-9])")

    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith("# Summary generated on "):
            generated_utc = line[len("# Summary generated on "):].strip()
            continue
        if "Unique trajectory" in line and line.startswith("#"):
            col_idx = parse_traj_header_indices(line)
            continue
        if not line or not line[0].isdigit():
            continue
        total_global += 1
        if ";" in line:
            parts = line.split(";")
            st_field = parts[col_idx["stations"]] if (col_idx and col_idx["stations"] < len(parts)) else parts[-1]
            row_codes = _station_set_from_field(st_field)
            is_ours = station_code in row_codes
        else:
            row_codes = set(re.findall(r"[A-Z]{2}[0-9A-Za-z]{4}", line))
            is_ours = bool(station_rx.search(line))
        if near_set:
            codes = row_codes & set(near_set)
            if codes:
                for c in codes:
                    counts[c] += 1
                if any(near_set[c] <= 100.0 for c in codes):
                    hit100 += 1
                if any(near_set[c] <= 50.0 for c in codes):
                    hit50 += 1
        if is_ours:
            our_count += 1
            if col_idx is None:
                col_idx = {"uid": 0, "utc": 2, "iau_no": 3, "iau_code": 4, "peak_mag": 76, "num_stat": 84, "stations": 85}
            our_recent.append(parse_traj_row(line, col_idx))
            if len(our_recent) > recent_limit:
                our_recent.pop(0)

    our_recent.reverse()
    return {
        "total_global": total_global,
        "counts": counts,
        "hit100": hit100,
        "hit50": hit50,
        "our_count": our_count,
        "our_recent": our_recent,
        "generated_utc": generated_utc,
    }


def fetch_traj_summary(url, station_code, near_set=None, timeout=60, opener=urllib.request.urlopen):
    """Stream and scan a GMN daily or monthly trajectory summary URL."""
    headers = dict(UA)
    headers["Accept-Encoding"] = "gzip"
    req = urllib.request.Request(url, headers=headers)
    with opener(req, timeout=timeout) as resp:
        return scan_traj_lines(_iter_response_lines(resp), station_code, near_set=near_set)


def build_scorecard(station_code, lat, lon, data_dir, csv_path, prev_scorecard=None,
                    now_utc=None, opener=urllib.request.urlopen, include_monthly=True):
    """Build the complete scorecard payload including GMN live verification."""
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    near = load_nearby_stations(csv_path, lat, lon)
    our_count, our_date, our_dir = read_local_latest_night(data_dir, station_code)

    prev = prev_scorecard if isinstance(prev_scorecard, dict) and prev_scorecard.get("our_code") == station_code else {}

    # 1. GMN yesterday summary (also counts neighbours + our_traj_yesterday)
    try:
        yday = fetch_traj_summary(TRAJ_YESTERDAY_URL, station_code, near_set=near, timeout=45, opener=opener)
    except Exception:
        yday = {"total_global": 0, "counts": {c: 0 for c in near}, "hit100": 0, "hit50": 0,
                "our_count": 0, "our_recent": [], "generated_utc": None}

    neigh = sorted(
        [{"code": c, "dist": round(near[c], 1), "count": yday["counts"][c],
          "url": WEBLOG_TMPL.format(country=c[:2], code=c)}
         for c in near if yday["counts"].get(c, 0) > 0],
        key=lambda x: (-x["count"], x["dist"]),
    )

    # 2. GMN weblog live check
    weblog = check_gmn_weblog(station_code, our_dir=our_dir, timeout=15, opener=opener)
    weblog_stale = False
    if weblog["http_status"] is None and isinstance(prev.get("gmn_weblog"), dict) and prev["gmn_weblog"].get("http_status") is not None:
        kept = dict(prev["gmn_weblog"])
        kept["last_error"] = weblog["error"]
        kept["checked_utc"] = weblog["checked_utc"]
        weblog = kept
        weblog_stale = True

    # 3. GMN current-month solved trajectories (streamed gzip)
    ym = now_utc.strftime("%Y%m")
    month_label = now_utc.strftime("%Y-%m")
    monthly_url = TRAJ_MONTHLY_TMPL.format(ym=ym)
    our_traj_month = None
    our_traj_recent = []
    monthly_generated_utc = None
    monthly_error = None
    monthly_stale = False
    if include_monthly:
        try:
            mon = fetch_traj_summary(monthly_url, station_code, near_set=None, timeout=60, opener=opener)
            our_traj_month = mon["our_count"]
            our_traj_recent = mon["our_recent"]
            monthly_generated_utc = mon["generated_utc"]
        except Exception as e:
            monthly_error = str(e)
            if prev.get("month_label") == month_label and prev.get("our_traj_month") is not None:
                our_traj_month = prev.get("our_traj_month")
                our_traj_recent = prev.get("our_traj_recent") or []
                monthly_generated_utc = prev.get("monthly_generated_utc")
                monthly_stale = True
    elif prev.get("month_label") == month_label:
        our_traj_month = prev.get("our_traj_month")
        our_traj_recent = prev.get("our_traj_recent") or []
        monthly_generated_utc = prev.get("monthly_generated_utc")

    return {
        "our_code": station_code,
        "our_count": our_count,
        "our_date": our_date,
        "our_dir": our_dir,
        "total_global": yday["total_global"],
        "near_within_100": yday["hit100"],
        "near_within_50": yday["hit50"],
        "n_near": len(near),
        "n_active": len(neigh),
        "neighbours": neigh[:24],
        "gmn_weblog": weblog,
        "weblog_stale": weblog_stale,
        "yesterday_generated_utc": yday["generated_utc"],
        "our_traj_yesterday": yday["our_count"],
        "month_label": month_label,
        "our_traj_month": our_traj_month,
        "our_traj_recent": our_traj_recent,
        "monthly_generated_utc": monthly_generated_utc,
        "monthly_stale": monthly_stale,
        "monthly_error": monthly_error,
        "generated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    include_monthly = "--skip-monthly" not in argv
    try:
        cfg = load_station_config()
    except RuntimeError as e:
        sys.exit(str(e))

    out_path = os.path.join(HERE, "scorecard.json")
    prev = None
    if os.path.isfile(out_path):
        try:
            with open(out_path, encoding="utf-8") as fh:
                prev = json.load(fh)
        except Exception:
            prev = None

    out = build_scorecard(
        cfg["station_code"],
        cfg["lat"],
        cfg["lon"],
        cfg["data_dir"],
        os.path.join(HERE, "uk_stations.csv"),
        prev_scorecard=prev,
        include_monthly=include_monthly,
    )
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)
    os.replace(tmp_path, out_path)

    wb = out.get("gmn_weblog") or {}
    wb_str = f"weblog HTTP {wb.get('http_status')} ({wb.get('nights')} nights)"
    mon_str = f"{out['our_traj_month']} in {out['month_label']}" if out["our_traj_month"] is not None else "monthly n/a"
    print(
        f"scorecard: {out['our_code']} local={out['our_count']} ({out['our_date']}); "
        f"gmn={wb_str}, solved yesterday={out['our_traj_yesterday']}, {mon_str}; "
        f"neighbours={out['near_within_100']}<100km / "
        f"{out['near_within_50']}<50km ({out['n_active']}/{out['n_near']} active); "
        f"global={out['total_global']}"
    )


if __name__ == "__main__":
    main()
