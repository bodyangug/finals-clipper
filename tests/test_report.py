from __future__ import annotations

import json
import zipfile
from datetime import datetime
from pathlib import Path

from finals_clipper import report


def test_the_report_holds_the_log_and_config_without_secrets(tmp_path: Path) -> None:
    home = Path("C:/Users/Player")
    config = tmp_path / "config.toml"
    config.write_text('[clip]\noutput_dir = "C:/Users/Player/Videos/Clips"\n', encoding="utf-8")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "session.log").write_text(
        "connected with s3cret-pw\nC:\\Users\\player\\AppData\\x\n", encoding="utf-8"
    )
    out = report.build(
        logs,
        config_path=config,
        logs=[logs / "session.log", logs / "gone.log"],
        status=lambda: {"checks": [{"key": "obs", "summary": "pw s3cret-pw"}], "clips": [1, 2]},
        obs_setup=lambda: {"ready": True},
        secrets=["s3cret-pw", ""],
        machine=lambda: {"gpu": "RTX"},
        home=home,
        now=datetime(2026, 12, 16, 18, 0, 0),
    )
    assert out.name == "finals-clipper-report-20261216-180000.zip"
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        text = {n: zf.read(n).decode("utf-8") for n in names}
    assert names == {
        "README.txt", "machine.json", "config.toml", "status.json", "obs-setup.json",
        "logs/session.log",
    }  # fmt: skip
    joined = "\n".join(text.values())
    assert "s3cret-pw" not in joined and "Player" not in joined and "player" not in joined
    assert "%USERPROFILE%/Videos/Clips" in text["config.toml"]
    assert "%USERPROFILE%\\AppData" in text["logs/session.log"]
    status = json.loads(text["status.json"])
    assert status["clips_count"] == 2 and "clips" not in status


def test_a_failing_part_does_not_stop_the_report(tmp_path: Path) -> None:
    def broken() -> dict[str, object]:
        raise RuntimeError("no status")

    out = report.build(
        tmp_path,
        config_path=tmp_path / "missing.toml",
        logs=[],
        status=broken,
        machine=lambda: {},
    )
    with zipfile.ZipFile(out) as zf:
        errors = zf.read("errors.txt").decode("utf-8")
    assert "status.json: no status" in errors and "config.toml" in errors


def test_the_log_tail_starts_at_a_whole_line(tmp_path: Path) -> None:
    log = tmp_path / "a.log"
    log.write_bytes("".join(f"line {i}\n" for i in range(1000)).encode())
    end = report.tail(log, limit=100)
    assert end.startswith("line ") and end.endswith("line 999\n") and len(end) <= 100
