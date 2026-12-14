import json
from pathlib import Path

import pytest

from src.config import ConfigError, load_config, parse_config

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_config_is_valid():
    cfg = load_config(ROOT / "config.json")
    assert cfg.timezone == "Asia/Manila"
    assert (cfg.schedule.hour, cfg.schedule.minute) == (23, 30)
    assert cfg.monitoring.policy == "conservative"
    assert cfg.commit_message("2026-12-14") == "chore: automated daily maintenance [2026-12-14]"


def test_workflow_cron_matches_config():
    workflow = (ROOT / ".github" / "workflows" / "daily-auto-push.yml").read_text(encoding="utf-8")
    assert 'cron: "30 15 * * *"' in workflow
    assert "contents: write" in workflow
    assert "--force" not in workflow


@pytest.mark.parametrize(
    "data, match",
    [
        ({"timezone": "Asia/Atlantis"}, "Unknown timezone"),
        ({"bogus": 1}, "Unknown key"),
        ({"monitoring": {"policy": "yolo"}}, "monitoring.policy"),
        ({"monitoring": {"max_event_pages": 9}}, "between 1 and 3"),
        ({"monitoring": {"qualifying_activity_types": ["push", "star"]}}, "subset"),
        ({"monitoring": {"excluded_repositories": ["noslash"]}}, "owner/name"),
        ({"commit": {"branch": "bad..name"}}, "valid branch"),
        ({"commit": {"record_directory": "../outside"}}, "relative path"),
        ({"commit": {"record_directory": ".git/hooks"}}, "relative path"),
        ({"commit": {"message_template": "no placeholder"}}, "{date}"),
        ({"commit": {"message_template": "x {date} {other}"}}, "only use"),
        ({"commit": {"author_email": "not-an-email"}}, "email"),
        ({"schedule": {"hour": 24}}, "between 0 and 23"),
        ({"retry": {"max_attempts": True}}, "integer"),
        ({"fail_on_inconclusive": "yes"}, "true or false"),
        ({"api_url": "http://api.github.com"}, "https"),
    ],
)
def test_invalid_values_rejected(data, match):
    with pytest.raises(ConfigError, match=match):
        parse_config(data)


def test_invalid_json_rejected(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(p)


def test_read_dotenv(tmp_path):
    from src.config import read_dotenv

    p = tmp_path / ".env"
    p.write_text('# comment\nGITSTREAK_READ_TOKEN="abc"\nexport GITSTREAK_DRY_RUN=true\nnoequals\n', encoding="utf-8")
    assert read_dotenv(p) == {"GITSTREAK_READ_TOKEN": "abc", "GITSTREAK_DRY_RUN": "true"}
    assert read_dotenv(tmp_path / "missing") == {}


def test_missing_file_rejected(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.json")
