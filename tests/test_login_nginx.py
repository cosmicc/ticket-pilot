"""Keep the same sign-in request limit on both supported Nginx deployments."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("path", ["docker/nginx/templates/default.conf.template", "docs/external-nginx-ticket-pilot.conf"])
def test_nginx_shares_one_ip_limit_across_login_posts_only(path: str) -> None:
    """The normalized path omits query strings and empty keys exempt other traffic."""

    config = (ROOT / path).read_text(encoding="utf-8")
    login_map = config.split('map "$request_method:$uri" $ticket_pilot_login_ip {', 1)[1].split("}", 1)[0]
    assert {line.strip() for line in login_map.splitlines() if line.strip()} == {
        'default "";',
        '"POST:/login" $ticket_pilot_client_ip;',
        '"POST:/login/passkey/options" $ticket_pilot_client_ip;',
        '"POST:/login/passkey/verify" $ticket_pilot_client_ip;',
    }
    assert "limit_req_zone $ticket_pilot_login_ip zone=ticket_pilot_login:1m rate=30r/m;" in config
    server_settings = config.split("server {", 1)[1].split("location ", 1)[0]
    assert "limit_req zone=ticket_pilot_login burst=29 nodelay;" in server_settings
    assert "limit_req_status 429;" in server_settings
    assert "error_page 429 /errors/429.html;" in server_settings
