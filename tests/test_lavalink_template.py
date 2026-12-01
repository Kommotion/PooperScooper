"""Lavalink application.yml.template and write_lavalink_config checks.

Completely offline: no live Discord, no live Lavalink, no network calls.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from cogs.utils.lavalink_server import LavalinkSettings, write_lavalink_config

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO_ROOT / "lavalink" / "application.yml.template"


def test_lavalink_template_has_no_lavalyrics_and_preserves_all_placeholders():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")

    expected_placeholders = {
        "{{SPOTIFY_CLIENT_ID}}",
        "{{SPOTIFY_SECRET}}",
        "{{SPOTIFY_COUNTRY_CODE}}",
        "{{DEEZER_ARL}}",
        "{{YTDLP_PATH}}",
        "{{LAVALINK_PORT}}",
        "{{LAVALINK_PASSWORD}}",
    }
    found_placeholders = set(re.findall(r"\{\{[A-Z0-9_]+\}\}", text))
    assert found_placeholders == expected_placeholders

    rendered = text
    for placeholder, value in (
        ("{{SPOTIFY_CLIENT_ID}}", "id"),
        ("{{SPOTIFY_SECRET}}", "secret"),
        ("{{SPOTIFY_COUNTRY_CODE}}", "US"),
        ("{{DEEZER_ARL}}", ""),
        ("{{YTDLP_PATH}}", "C:/yt-dlp.exe"),
        ("{{LAVALINK_PORT}}", "2333"),
        ("{{LAVALINK_PASSWORD}}", "pass"),
    ):
        rendered = rendered.replace(placeholder, value)

    parsed = yaml.safe_load(rendered)

    plugins_list = parsed["lavalink"]["plugins"]
    assert {"dependency": "com.github.topi314.lavasrc:lavasrc-plugin:4.8.3"} in plugins_list
    assert all("lavalyrics" not in str(entry).lower() for entry in plugins_list)

    assert "lavalyrics" not in parsed["plugins"]
    assert "lyrics-sources" not in parsed["plugins"]["lavasrc"]
    assert parsed["plugins"]["lavasrc"]["sources"]["deezer"] is False
    assert parsed["lavalink"]["server"]["sources"]["local"] is True


def test_write_lavalink_config_sets_deezer_source_and_cleans_lavalyrics_jar(tmp_path):
    (tmp_path / "application.yml.template").write_text(
        TEMPLATE_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    fake_ytdlp = tmp_path / "yt-dlp.exe"
    fake_ytdlp.write_text("", encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    leftover_lavalyrics = plugins_dir / "lavalyrics-plugin-1.1.0.jar"
    leftover_lavalyrics.write_bytes(b"old-lavalyrics")
    keep_lavasrc = plugins_dir / "lavasrc-plugin-4.8.3.jar"
    keep_lavasrc.write_bytes(b"keep-lavasrc")

    settings = LavalinkSettings(
        enabled=True,
        managed=True,
        auto_start=False,
        kill_existing=False,
        host="localhost",
        port=2333,
        password="test-password",
        java_executable="java",
        directory=tmp_path,
        ytdlp_executable=str(fake_ytdlp),
        spotify_country_code="US",
        deezer_arl="fake-arl-token",
        startup_timeout_seconds=30,
    )
    output_path = write_lavalink_config(
        settings,
        {"spotify_client_id": "cid", "spotify_secret": "csec"},
    )
    parsed = yaml.safe_load(output_path.read_text(encoding="utf-8"))

    assert parsed["plugins"]["lavasrc"]["sources"]["deezer"] is True
    assert "lyrics-sources" not in parsed["plugins"]["lavasrc"]
    assert "lavalyrics" not in parsed["plugins"]
    assert parsed["lavalink"]["server"]["sources"]["local"] is True

    assert not leftover_lavalyrics.exists()
    assert keep_lavasrc.exists()
