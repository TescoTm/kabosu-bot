import asyncio
import hashlib
import http.cookiejar
import json
import urllib.error
import urllib.request


class KabosuApiError(Exception):
    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class KabosuApiClient:
    def __init__(self, base_url, auth_raw, device_id=None, timeout=20, user_agent=None):
        self.base_url = base_url.rstrip("/")
        self.auth_raw = auth_raw
        self.device_id = device_id or hashlib.md5(auth_raw.encode("utf-8")).hexdigest()
        self.timeout = int(timeout)
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        )
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.revision = None
        self.state = None

    def _headers(self, is_json=True):
        h = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/inside",
        }
        if is_json:
            h["Content-Type"] = "application/json"
        return h

    def _sync_request(self, path, data=None, method="POST"):
        url = f"{self.base_url}{path}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(is_json=(data is not None)),
            method=method,
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                return resp.status, parsed
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"error": raw or str(exc)}
            return exc.code, parsed

    async def entry(self):
        status, data = await asyncio.to_thread(
            self._sync_request,
            "/entry",
            {"auth": self.auth_raw},
            "POST",
        )
        if status not in (200, 204):
            msg = data.get("error") if isinstance(data, dict) else f"entry HTTP {status}"
            raise KabosuApiError(status, msg, data)
        return True

    async def get_locks(self):
        status, data = await asyncio.to_thread(
            self._sync_request,
            "/locks",
            None,
            "GET",
        )
        if status != 200:
            raise KabosuApiError(status, f"locks HTTP {status}", data)
        return data

    async def act(self, action, payload=None):
        body = {
            "action": action,
            "auth": self.auth_raw,
            "device": self.device_id,
        }
        if self.revision is not None and action not in ("account", "state", "verify"):
            body["revision"] = self.revision
        if payload:
            for k, v in payload.items():
                if v is not None:
                    body[k] = v

        status, data = await asyncio.to_thread(self._sync_request, "/api", body, "POST")
        if status in (401, 403, 503):
            raise KabosuApiError(status, data.get("error", f"locked HTTP {status}"), data)
        if status >= 400:
            raise KabosuApiError(status, data.get("error", f"api HTTP {status}"), data)
        if isinstance(data, dict) and "revision" in data:
            self.revision = data["revision"]
            self.state = data
        return data
