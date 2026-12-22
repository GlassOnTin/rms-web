import datetime
import gzip
import io
import json
import os
import time
import urllib.error
import urllib.request

import pytest

import make_scorecard
import rms_prerelease_sync
import rms_web


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResp:
    def __init__(self, body_bytes, status=200, headers=None):
        self._bio = io.BytesIO(body_bytes)
        self.status = status
        self.headers = _FakeHeaders(headers or {})

    def read(self, n=-1):
        return self._bio.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _gmn_row(uid, utc, iau_no, iau_code, peak_mag, stations):
    cols = [""] * 86
    cols[0] = uid
    cols[2] = utc
    cols[3] = str(iau_no)
    cols[4] = iau_code
    cols[76] = peak_mag
    st_list = [s.strip() for s in stations.split(",") if s.strip()]
    cols[84] = str(len(st_list))
    cols[85] = stations
    return "; ".join(cols)


def _gmn_header():
    h1 = ["# Summary generated on 2026-12-16 00:02:10+00:00 UTC"]
    c1 = [""] * 86
    c1[0] = "Unique trajectory"
    c1[2] = "Beginning"
    c1[3] = "IAU"
    c1[4] = "IAU"
    c1[76] = "Peak"
    c1[84] = "Num"
    c1[85] = "Participating stations"
    h1.append("# " + "; ".join(c1))
    return "\n".join(h1)


def test_parse_weblog_nights_and_missing():
    html = (
        '<a href="UK00E4_20261112_165631_813437_detected/">a</a>'
        '<a href="UK00E4_20261214_163648_706297_detected/">b</a>'
        '<a href="UK00E4_20261214_163648_706297_detected/">dup</a>'
        '<a href="UK00E40_20261215_160000_000000_detected/">other</a>'
    )
    nights, latest_dir, latest_date = make_scorecard.parse_weblog_nights(html, "UK00E4")
    assert len(nights) == 2
    assert latest_dir == "UK00E4_20261214_163648_706297"
    assert latest_date == "2026-12-14"
    assert make_scorecard.parse_weblog_nights("", "UK00DY") == ([], None, None)


def test_scan_traj_lines_word_boundary_and_gzip():
    # Match GMN's real-world LF+CR (\n\r) line endings as well as standard LF/CRLF.
    text = "\n\r".join([
        _gmn_header(),
        _gmn_row("20261214050012_x3k3h", "2026-12-14 05:00:12.210850", 4, "GEM", "-1.06", "UK007A,UK007B,UK00E4"),
        # UK00E40 must not match UK00E4
        _gmn_row("20261214051000_other", "2026-12-14 05:10:00.000000", -1, "...", "+0.10", "UK007A,UK00E40"),
        _gmn_row("20261214054808_oLZem", "2026-12-14 05:48:08.327900", 4, "GEM", "-2.50", "UK0031,UK007B,UK00E4"),
    ])
    gz = gzip.compress(text.encode("utf-8"))
    def opener(req, timeout=60):
        return _FakeResp(gz, 200, {"Content-Encoding": "gzip"})

    res = make_scorecard.fetch_traj_summary("https://example.invalid/m.txt", "UK00E4", opener=opener)
    assert res["total_global"] == 3
    assert res["our_count"] == 2
    assert [r["uid"] for r in res["our_recent"]] == ["20261214054808_oLZem", "20261214050012_x3k3h"]
    assert res["our_recent"][0]["shower"] == "4 GEM"
    assert res["our_recent"][0]["abs_mag"] == "-2.50"
    assert res["generated_utc"] == "2026-12-16 00:02:10+00:00 UTC"


def test_build_scorecard_handles_404_and_monthly_fallback(tmp_path):
    csv_p = tmp_path / "uk_stations.csv"
    csv_p.write_text("UK007B,51.20,-1.10\n", encoding="utf-8")
    arch = tmp_path / "ArchivedFiles" / "UK00DY_20261214_163648_000000"
    arch.mkdir(parents=True)
    (arch / "FTPdetectinfo_UK00DY_20261214_163648_000000.txt").write_text(
        "Meteor Count = 000002\n", encoding="utf-8"
    )

    yday_txt = "\n".join([
        _gmn_header(),
        _gmn_row("20261214050012_x3k3h", "2026-12-14 05:00:12.210850", 4, "GEM", "-1.06", "UK007B,UK00E4"),
    ])

    def opener(req, timeout=60):
        u = req.full_url
        if "traj_summary_yesterday" in u:
            return _FakeResp(yday_txt.encode("utf-8"), 200)
        if "/weblog/UK/UK00DY/" in u:
            raise urllib.error.HTTPError(u, 404, "Not Found", {}, None)
        if "traj_summary_monthly_" in u:
            raise TimeoutError("timed out")
        raise AssertionError(u)

    now = datetime.datetime(2026, 12, 16, 8, 30, tzinfo=datetime.timezone.utc)
    prev = {
        "our_code": "UK00DY",
        "month_label": "2026-12",
        "our_traj_month": 0,
        "our_traj_recent": [],
        "monthly_generated_utc": "prev-ts",
    }
    sc = make_scorecard.build_scorecard(
        "UK00DY", 50.90, -1.06, str(tmp_path), str(csv_p),
        prev_scorecard=prev, now_utc=now, opener=opener,
    )
    assert sc["our_count"] == 2
    assert sc["gmn_weblog"]["live"] is False
    assert sc["gmn_weblog"]["http_status"] == 404
    assert sc["our_traj_yesterday"] == 0
    assert sc["our_traj_month"] == 0
    assert sc["monthly_stale"] is True
    assert "timed out" in sc["monthly_error"]

    html_404 = rms_web.render_scorecard_html(sc)
    assert "HTTP 404" in html_404
    assert "Not activated on GMN weblog" in html_404

    # Live station + trajectories rendering
    sc["our_code"] = "UK00E4"
    sc["gmn_weblog"] = {
        "url": "https://globalmeteornetwork.org/weblog/UK/UK00E4/",
        "http_status": 200,
        "live": True,
        "nights": 44,
        "latest_dir": "UK00E4_20261214_163648_706297",
        "latest_date": "2026-12-14",
        "matches_local": True,
    }
    sc["our_dir"] = "UK00E4_20261214_163648_706297"
    sc["our_traj_month"] = 3
    sc["our_traj_recent"] = [{
        "uid": "20261214054808_oLZem",
        "utc": "2026-12-14 05:48:08.32",
        "shower": "4 GEM",
        "abs_mag": "-2.50",
        "num_stat": 3,
        "stations": "UK0031,UK007B,UK00E4",
    }]
    html_live = rms_web.render_scorecard_html(sc)
    assert "Verified on GMN" in html_live
    assert "44 nights" in html_live
    assert "20261214054808_oLZem" in html_live


def test_sync_gate_defers_cloudy_night_after_prior_detections(tmp_path):
    night = "UK00E4_20261215_163659_136628"
    cap = tmp_path / "CapturedFiles" / night
    cap.mkdir(parents=True)
    now_ts = time.time()
    for i in range(25):
        p = cap / f"FF_UK00E4_20261216_02{i:02d}00_000_0000000.fits"
        p.write_bytes(b"")
        os.utime(p, (now_ts - 60, now_ts - 60))

    logs = tmp_path / "logs"
    logs.mkdir()
    now_utc = datetime.datetime(2026, 12, 16, 2, 42, 0)
    lines = []
    # Earlier clear spell with a detection at 21:35 UTC (well before 20m/5m lookback)
    lines.append("2026/12/15 21:35:38-INFO-DetectStarsAndMeteors-line:254 - FF_UK00E4_20261215_213516_544_0446720.fits detected meteors: 2")
    # Overcast last 20 min (02:23 .. 02:41)
    for k in range(18):
        ts = (now_utc - datetime.timedelta(minutes=18 - k)).strftime("%Y/%m/%d %H:%M:%S")
        lines.append(f"{ts}-INFO-DetectStarsAndMeteors-line:242 - Detected stars: 0")
    (logs / "log_UK00E4_20261215_123630_001.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    sup = {"unit": "rms-capture-fireball.service", "loaded": True, "active": True, "supervised": True, "main_pid": 1234}
    gate = rms_prerelease_sync.evaluate_safety_gate(
        str(tmp_path), 50.90, -1.06, utc_now=now_utc, now_ts=now_ts, proc_lines=[], supervisor_info=sup
    )
    assert gate["allow"] is False
    assert gate["session_meteors"] == 1
    assert "avoid splitting night" in gate["reason"]

    # Overcast night with 0 detections all session IS allowed
    (logs / "log_UK00E4_20261215_123630_001.log").write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")
    gate_empty = rms_prerelease_sync.evaluate_safety_gate(
        str(tmp_path), 50.90, -1.06, utc_now=now_utc, now_ts=now_ts, proc_lines=[], supervisor_info=sup
    )
    assert gate_empty["allow"] is True
    assert gate_empty["window"] == "safe_cloudy_night"
