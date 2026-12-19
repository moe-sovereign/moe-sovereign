"""moe-admin must not write the database password into its startup log."""
from pathlib import Path


def test_startup_log_redacts_credentials():
    src = Path("admin_ui/app.py").read_text()
    line = next(l for l in src.splitlines() if "User DB initialized" in l)
    assert "***@" in line and "db.DB_PATH}" not in line
