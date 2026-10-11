"""The bundled proxy preserves client limits without trusting direct API clients."""

import ipaddress
from pathlib import Path
import re

import httpx
import pytest
from uvicorn import Config
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
import yaml

from internal.config.settings import get_settings

ROOT = Path(__file__).resolve().parents[1]


def proxy_config(environment=None):
    environment = environment or {}
    config = yaml.safe_load((ROOT / "docker-compose.yml").read_text())

    def expand(value):
        return re.sub(r"\$\{(\w+):-([^}]+)\}",
                      lambda match: environment.get(match[1]) or match[2], value)

    api = config["services"]["streamweave-api"]
    web = config["services"]["streamweave-web"]
    return config, api, web, expand


@pytest.mark.parametrize("environment", [{}, {
    "API_PROXY_SUBNET": "172.30.252.0/29", "WEB_PROXY_IP": "172.30.252.3",
    "API_PROXY_IP": "172.30.252.4",
}])
def test_proxy_network_and_trust_use_the_same_configured_address(environment):
    config, api, web, expand = proxy_config(environment)
    proxy_ip = expand(web["networks"]["api_proxy"]["ipv4_address"])
    api_ip = expand(api["networks"]["api_proxy"]["ipv4_address"])
    subnet = expand(config["networks"]["api_proxy"]["ipam"]["config"][0]["subnet"])
    assert expand(api["environment"]["FORWARDED_ALLOW_IPS"]) == proxy_ip
    assert ipaddress.ip_address(proxy_ip) in ipaddress.ip_network(subnet).hosts()
    assert ipaddress.ip_address(api_ip) in ipaddress.ip_network(subnet).hosts()
    assert api_ip != proxy_ip
    assert set(api["networks"]) == {"default", "api_proxy"}
    assert set(web["networks"]) == {"api_proxy"}
    assert [name for name, service in config["services"].items()
            if "api_proxy" in service.get("networks", {})] == ["streamweave-api", "streamweave-web"]
    nginx = (ROOT / "apps/web/nginx.conf").read_text()
    forwarded_headers = re.findall(r"proxy_set_header X-Forwarded-For\s+([^;]+);", nginx)
    assert forwarded_headers and set(forwarded_headers) == {"$remote_addr"}
    for location in re.findall(r"location\s+[^{}]+\{([^{}]+)\}", nginx):
        if "proxy_pass" in location:
            assert "proxy_set_header X-Forwarded-For $remote_addr;" in location


async def test_web_clients_have_independent_login_limits(monkeypatch):
    from apps.api.main import app
    import apps.api.routes.auth as auth
    import internal.security.rate_limit as limits

    _, api, _, expand = proxy_config()
    proxy_ip = expand(api["environment"]["FORWARDED_ALLOW_IPS"])
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", proxy_ip)
    monkeypatch.setattr(limits, "get_settings", lambda: get_settings().model_copy(
        update={"rate_limit_per_minute": 1},
    ))

    async def wrong_password(*args):
        return False

    monkeypatch.setattr(auth, "verify_password_async", wrong_password)
    proxied_app = ProxyHeadersMiddleware(app, trusted_hosts=Config(app).forwarded_allow_ips)
    transport = httpx.ASGITransport(app=proxied_app, client=(proxy_ip, 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for forwarded, expected in [("192.0.2.10", 401), ("192.0.2.10", 429), ("192.0.2.11", 401)]:
            response = await client.post("/api/v1/auth/login", headers={"X-Forwarded-For": forwarded},
                                         json={"username": "admin", "password": "wrong"})
            assert response.status_code == expected


async def test_direct_api_client_cannot_change_login_bucket_with_forwarded_header(monkeypatch):
    from apps.api.main import app
    import apps.api.routes.auth as auth
    import internal.security.rate_limit as limits

    _, api, _, expand = proxy_config()
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", expand(api["environment"]["FORWARDED_ALLOW_IPS"]))
    monkeypatch.setattr(limits, "get_settings", lambda: get_settings().model_copy(
        update={"rate_limit_per_minute": 1},
    ))

    async def wrong_password(*args):
        return False

    monkeypatch.setattr(auth, "verify_password_async", wrong_password)
    proxied_app = ProxyHeadersMiddleware(app, trusted_hosts=Config(app).forwarded_allow_ips)
    transport = httpx.ASGITransport(app=proxied_app, client=("192.0.2.20", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for forwarded, expected in [("192.0.2.10", 401), ("192.0.2.11", 429)]:
            response = await client.post("/api/v1/auth/login", headers={"X-Forwarded-For": forwarded},
                                         json={"username": "admin", "password": "wrong"})
            assert response.status_code == expected
