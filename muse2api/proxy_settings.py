"""Proxy settings live with the account. Only the public projection leaves the server."""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool


class ProxyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    quick: SecretStr = SecretStr("")
    name: str = Field("", max_length=260)
    protocol: str = "http"
    host: str = ""
    port: int | str | None = None
    username: str = ""
    password: SecretStr = SecretStr("")
    clear_password: StrictBool = False
    enabled: StrictBool = True

    def resolve(self, previous: dict | None = None) -> dict:
        previous = previous or {}
        quick = self.quick.get_secret_value().strip()
        protocol = self.protocol.strip().lower()
        host, port = self.host.strip(), self.port
        username, password = self.username, self.password.get_secret_value()
        if quick:
            try:
                if len(quick) > 2048 or re.search(r"[\x00-\x1f\x7f]", quick):
                    raise ValueError
                if "://" in quick:
                    parsed = urlsplit(quick)
                    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
                        raise ValueError
                    protocol, host, port = parsed.scheme, parsed.hostname, parsed.port
                    username = unquote(parsed.username or "", errors="strict")
                    password = unquote(parsed.password or "", errors="strict")
                else:
                    parts = quick.split(":", 3)
                    if len(parts) == 2:
                        host, port = parts
                        username = password = ""
                    else:
                        host, port, username, password = parts
            except ValueError:
                raise ValueError("Định dạng nhập nhanh proxy không hợp lệ.") from None
        if protocol not in {"http", "https", "socks5"}:
            raise ValueError("Chỉ hỗ trợ HTTP, HTTPS và SOCKS5.")
        host = normalize_host(host)
        if not re.fullmatch(r"[0-9]{1,5}", str(port)) or not 1 <= int(port) <= 65535:
            raise ValueError("Port phải từ 1 đến 65535.")
        route = dict(protocol=protocol, host=host, port=int(port), username=username)
        if self.clear_password:
            password = ""
        elif not quick and not password and previous.get("password"):
            if any(previous.get(k) != v for k, v in route.items()):
                raise ValueError("Khi đổi địa chỉ, giao thức hoặc Username, hãy nhập lại hoặc xóa mật khẩu.")
            password = previous["password"]
        if (bool(username) != bool(password)
                or any(len(v.encode()) > 255 or re.search(r"[\x00-\x1f\x7f]", v)
                       for v in (username, password))
                or (protocol != "socks5" and ":" in username)):
            raise ValueError("Nhập đủ Username và Password hợp lệ hoặc bỏ trống cả hai.")
        name = self.name.strip() or f"{host}:{int(port)}"
        result = dict(**route, name=name, password=password, enabled=self.enabled)
        if all(previous.get(k) == result[k] for k in (*route, "password")):
            for key in ("last_test", "last_muse_test"):
                result[key] = previous.get(key)
        return result


def normalize_host(host: str | None) -> str:
    if not host or "%" in host:
        raise ValueError("IP hoặc tên máy chủ không hợp lệ.")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if (len(host) > 253 or re.fullmatch(r"[\d.]+", host)
            or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                       for label in host.split("."))):
        raise ValueError("IP hoặc tên máy chủ không hợp lệ.")
    return host.lower()


def public_proxy(proxy: dict | None) -> dict | None:
    if not proxy:
        return None
    fields = ("name", "protocol", "host", "port", "username", "enabled",
              "last_test", "last_muse_test", "change_id")
    return {k: proxy.get(k) for k in fields} | {"has_password": bool(proxy.get("password"))}
