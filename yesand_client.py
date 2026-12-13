"""Async client for YesAnd Studio (Light AI video generation backend)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp


class YesAndError(RuntimeError):
    def __init__(self, status: int, message: str, code: Optional[str] = None):
        super().__init__(f"[{status}] {message}")
        self.status = status
        self.message = message
        self.code = code


@dataclass
class UploadedMedia:
    url: str
    kind: str  # "image" | "video" | "audio"
    label: str = ""
    seconds: Optional[float] = None


@dataclass
class GenerationResult:
    node_id: str
    job_id: str
    video_url: str
    credits: Optional[int] = None
    model: str = ""
    raw_node: dict[str, Any] = field(default_factory=dict)


def parse_supabase_cookie(cookie_str: str) -> dict[str, Any]:
    """Decode Supabase chunked or single auth cookie into a session dict."""
    raw = cookie_str.strip()
    if raw.startswith("{"):
        return json.loads(raw)

    parts: dict[int, str] = {}
    single_val: Optional[str] = None
    for seg in raw.split(";"):
        seg = seg.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k = k.strip()
        v = v.strip()
        m = re.match(r"sb-[^-]+-auth-token\.(\d+)$", k)
        if m:
            parts[int(m.group(1))] = v
        elif re.match(r"sb-[^-]+-auth-token$", k):
            single_val = v

    if parts:
        joined = "".join(parts[i] for i in sorted(parts))
    elif single_val is not None:
        joined = single_val
    else:
        joined = raw

    if joined.startswith("base64-"):
        joined = joined[7:]

    pad = "=" * (-len(joined) % 4)
    decoded = base64.urlsafe_b64decode(joined + pad).decode("utf-8")
    return json.loads(decoded)


class YesAndClient:
    """Async client for YesAnd Studio video generation with auto token refresh."""

    def __init__(
        self,
        *,
        auth_cookie: str,
        project_id: str = "",
        scene_base: str = "https://agent-staging.inspova.ai",
        core_base: str = "https://core-staging.yesand.ai",
        supabase_url: str = "https://evnzrtcnsakcegzccctf.supabase.co",
        supabase_anon_key: str = "sb_publishable_lqKPWm-ssuwO8sfP-cL6Lg_KESjbczf",
        storage_bucket: str = "inspova-images",
        session_cache_path: Optional[Path] = None,
    ):
        self.project_id = project_id.strip()
        self.scene_base = scene_base.rstrip("/")
        self.core_base = core_base.rstrip("/")
        self.supabase_url = supabase_url.rstrip("/")
        self.supabase_anon_key = supabase_anon_key
        self.storage_bucket = storage_bucket
        self.session_cache_path = session_cache_path or Path(".yesand_session.json")

        self._http: Optional[aiohttp.ClientSession] = None
        self._auth_lock = asyncio.Lock()

        # Load initial session (prefer cached refreshed session if newer)
        parsed = parse_supabase_cookie(auth_cookie)
        if self.session_cache_path.exists():
            try:
                cached = json.loads(self.session_cache_path.read_text(encoding="utf-8"))
                if cached.get("expires_at", 0) > parsed.get("expires_at", 0) and cached.get("refresh_token"):
                    parsed = cached
            except Exception:
                pass

        self._access_token: str = parsed["access_token"]
        self._refresh_token: str = parsed.get("refresh_token", "")
        self._expires_at: float = float(parsed.get("expires_at", 0))
        self._user_id: str = parsed.get("user", {}).get("id", "")
        self._resolved_project_id: Optional[str] = None

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            timeout = aiohttp.ClientTimeout(total=180)
            self._http = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": "Mozilla/5.0 LightAI-Bot/1.0"},
            )
        return self._http

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()

    def _save_session_cache(self) -> None:
        try:
            payload = {
                "access_token": self._access_token,
                "refresh_token": self._refresh_token,
                "expires_at": self._expires_at,
                "user": {"id": self._user_id},
            }
            self.session_cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    async def _refresh_session(self) -> None:
        if not self._refresh_token:
            raise YesAndError(401, "Session expired and no refresh_token available.")
        http = await self._ensure_http()
        url = f"{self.supabase_url}/auth/v1/token?grant_type=refresh_token"
        headers = {
            "apikey": self.supabase_anon_key,
            "Content-Type": "application/json",
        }
        async with http.post(url, headers=headers, json={"refresh_token": self._refresh_token}) as resp:
            if resp.status >= 400:
                text = await resp.text()
                raise YesAndError(resp.status, f"Supabase token refresh failed: {text[:300]}")
            data = await resp.json()
            self._access_token = data["access_token"]
            if data.get("refresh_token"):
                self._refresh_token = data["refresh_token"]
            self._expires_at = float(data.get("expires_at") or (time.time() + int(data.get("expires_in", 3600))))
            if data.get("user", {}).get("id"):
                self._user_id = data["user"]["id"]
            self._save_session_cache()

    async def get_token(self, force_refresh: bool = False) -> str:
        async with self._auth_lock:
            now = time.time()
            if force_refresh or (self._expires_at and now >= self._expires_at - 120):
                await self._refresh_session()
            return self._access_token

    async def set_session_from_cookie(self, cookie_str: str) -> str:
        """Replace the active session with a new Supabase cookie; validates it first.

        Returns the account email. Raises YesAndError if the cookie is invalid.
        """
        try:
            parsed = parse_supabase_cookie(cookie_str)
            new_access = parsed["access_token"]
        except Exception as exc:
            raise YesAndError(400, f"Не удалось разобрать токен: {exc}") from exc

        async with self._auth_lock:
            old = (self._access_token, self._refresh_token, self._expires_at, self._user_id)
            self._access_token = new_access
            self._refresh_token = parsed.get("refresh_token", "")
            self._expires_at = float(parsed.get("expires_at", 0))
            self._user_id = parsed.get("user", {}).get("id", self._user_id)

        try:
            await self.get_credits()
        except Exception as exc:
            async with self._auth_lock:
                self._access_token, self._refresh_token, self._expires_at, self._user_id = old
            raise YesAndError(401, f"Токен не прошёл проверку: {exc}") from exc

        self._resolved_project_id = None
        self._save_session_cache()
        return str(parsed.get("user", {}).get("email", "?"))

    async def _request(
        self,
        base: str,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        retry_auth: bool = True,
        retries: int = 4,
    ) -> Any:
        http = await self._ensure_http()
        last_exc: Optional[Exception] = None

        for attempt in range(retries + 1):
            token = await self.get_token()
            url = f"{base}{path}"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            try:
                async with http.request(method, url, headers=headers, json=json_body) as resp:
                    if resp.status == 401 and retry_auth and self._refresh_token:
                        await self.get_token(force_refresh=True)
                        return await self._request(
                            base, method, path, json_body=json_body, retry_auth=False, retries=retries
                        )

                    if resp.status in (502, 503, 504) and attempt < retries:
                        await asyncio.sleep(min(2.0 * (attempt + 1), 8.0))
                        continue

                    if resp.status >= 400:
                        msg = f"HTTP {resp.status}"
                        code = None
                        try:
                            err = await resp.json()
                            detail = err.get("detail")
                            if isinstance(detail, str):
                                msg = detail
                            elif isinstance(detail, dict):
                                msg = detail.get("message") or json.dumps(detail)
                                code = detail.get("code")
                            elif isinstance(detail, list):
                                msg = "; ".join(
                                    f"{'.'.join(map(str, (item.get('loc') or [])[1:]))}: {item.get('msg', 'invalid')}"
                                    for item in detail
                                )
                            elif isinstance(err.get("error"), str):
                                msg = err["error"]
                        except Exception:
                            text = await resp.text()
                            if "<html" in text.lower() or "<title>" in text.lower():
                                m = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
                                title = m.group(1).strip() if m else f"HTTP {resp.status}"
                                msg = f"Сервер временно недоступен ({title})"
                            elif text:
                                msg = text[:300]
                        raise YesAndError(resp.status, msg, code=code)

                    return await resp.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(min(2.0 * (attempt + 1), 8.0))
                    continue
                raise YesAndError(503, f"Сетевая ошибка при обращении к серверу: {exc}") from exc

        raise YesAndError(503, f"Сервер не отвечает: {last_exc}")

    async def _scene(self, method: str, path: str, json_body: Any = None) -> Any:
        return await self._request(f"{self.scene_base}/scene", method, path, json_body=json_body)

    async def _core(self, method: str, path: str, json_body: Any = None) -> Any:
        return await self._request(self.core_base, method, path, json_body=json_body)

    async def ensure_project_id(self) -> str:
        """Verify configured project exists, otherwise pick an existing blank canvas or create one."""
        if self._resolved_project_id:
            return self._resolved_project_id

        projects = await self._scene("GET", "/projects")
        ids = {p["id"] for p in projects if isinstance(p, dict) and p.get("id")}
        if self.project_id and self.project_id in ids:
            self._resolved_project_id = self.project_id
            return self._resolved_project_id

        for p in projects:
            if isinstance(p, dict) and p.get("kind") == "blank" and not p.get("archived"):
                self._resolved_project_id = p["id"]
                return self._resolved_project_id

        created = await self._scene("POST", "/projects/blank", {"title": "Light AI Discord"})
        self._resolved_project_id = created["id"]
        return self._resolved_project_id

    async def get_models(self) -> list[dict[str, Any]]:
        data = await self._scene("GET", "/models")
        return [m for m in data.get("video", []) if not m.get("access", {}).get("locked")]

    async def get_credits(self) -> dict[str, int]:
        data = await self._core("GET", "/billing/overview?activity_limit=1")
        bal = data.get("balances") or {}
        purchased = int(bal.get("purchasedCredits") or 0)
        sub = int(bal.get("subscriptionCredits") or 0)
        return {
            "purchased": purchased,
            "subscription": sub,
            "total": purchased + sub,
        }

    async def upload_media(
        self,
        data: bytes,
        filename: str,
        content_type: str,
        kind: str,  # "image" | "video" | "audio"
    ) -> UploadedMedia:
        """Upload reference media to Supabase Storage and register it in YesAnd Studio."""
        http = await self._ensure_http()
        token = await self.get_token()

        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
        ext = re.sub(r"[^a-z0-9]", "", ext) or "bin"
        obj_name = f"{self._user_id}/{int(time.time() * 1000)}-{uuid.uuid4()}.{ext}"
        upload_url = f"{self.supabase_url}/storage/v1/object/{self.storage_bucket}/{obj_name}"

        headers = {
            "Authorization": f"Bearer {token}",
            "apikey": self.supabase_anon_key,
            "Content-Type": content_type or "application/octet-stream",
            "x-upsert": "false",
            "cache-control": "3600",
        }

        async with http.post(upload_url, headers=headers, data=data) as resp:
            if resp.status >= 400:
                err_text = await resp.text()
                raise YesAndError(resp.status, f"Media upload failed: {err_text[:300]}")

        public_url = f"{self.supabase_url}/storage/v1/object/public/{self.storage_bucket}/{obj_name}"
        reg = await self._scene("POST", "/uploads/register", {"url": public_url, "kind": kind})
        return UploadedMedia(
            url=reg.get("url") or public_url,
            kind=kind,
            label=filename,
            seconds=reg.get("seconds"),
        )

    async def generate_video(
        self,
        *,
        prompt: str,
        model: str = "seedance-2-5-flash",
        ratio: str = "16:9",
        duration: int = 5,
        resolution: Optional[str] = "720p",
        sound: bool = True,
        mode: str = "refs",
        ref_images: Optional[list[UploadedMedia]] = None,
        ref_videos: Optional[list[UploadedMedia]] = None,
        ref_audios: Optional[list[UploadedMedia]] = None,
        poll_interval: float = 3.0,
        timeout_seconds: float = 600.0,
        on_progress: Optional[Callable[[str, dict[str, Any]], Awaitable[None]]] = None,
    ) -> GenerationResult:
        """Create a free video node, attach references, start free_generate, and wait for video URL."""
        pid = await self.ensure_project_id()

        # 1. Create free video node
        node = await self._scene("POST", f"/projects/{pid}/free", {
            "ep": 1,
            "kind": "video",
            "x": 0,
            "y": 0,
        })
        nid = node["id"]

        # 2. Configure prompt, model, params, and references
        params: dict[str, Any] = {
            "ratio": ratio,
            "duration": int(duration),
            "sound": bool(sound),
            "mode": mode,
        }
        if resolution:
            params["resolution"] = resolution

        edit_payload: dict[str, Any] = {
            "ep": 1,
            "prompt": prompt,
            "model": model,
            "params": params,
        }
        if ref_images:
            edit_payload["refs"] = [
                {"url": m.url, **({"label": m.label} if m.label else {})}
                for m in ref_images
            ]
        if ref_videos:
            edit_payload["videos"] = [
                {
                    "url": m.url,
                    **({"label": m.label} if m.label else {}),
                    **({"seconds": m.seconds} if m.seconds is not None else {}),
                }
                for m in ref_videos
            ]
        if ref_audios:
            edit_payload["audios"] = [
                {
                    "url": m.url,
                    **({"label": m.label} if m.label else {}),
                    **({"seconds": m.seconds} if m.seconds is not None else {}),
                }
                for m in ref_audios
            ]

        await self._scene("PATCH", f"/projects/{pid}/free/{nid}", edit_payload)

        # 3. Quote credits
        price_info = await self._scene("POST", f"/projects/{pid}/free/{nid}/price", {"ep": 1})
        credits = int(price_info.get("credits") or 0)
        if price_info.get("locked"):
            raise YesAndError(403, f"Model '{model}' is locked for this account.")

        max_credits = max(credits + 50, int(credits * 1.5), 200)

        # 4. Start generation job
        job = await self._scene("POST", f"/projects/{pid}/jobs", {
            "kind": "free_generate",
            "params": {
                "ep": 1,
                "node": nid,
                "confirm": True,
                "max_credits": max_credits,
            },
        })
        job_id = job["id"]

        if on_progress:
            await on_progress("queued", {"credits": credits, "job_id": job_id, "node_id": nid})

        # 5. Poll job until completion
        start_time = time.monotonic()
        deadline = start_time + timeout_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            try:
                jobs = await self._scene("GET", f"/projects/{pid}/jobs?limit=30")
            except YesAndError as exc:
                if exc.status in (502, 503, 504):
                    continue
                raise

            current = next((j for j in jobs if j.get("id") == job_id), None)
            if not current:
                continue

            status = str(current.get("status") or "")
            if on_progress:
                await on_progress(status, {
                    "credits": credits,
                    "job_id": job_id,
                    "node_id": nid,
                    "elapsed": time.monotonic() - start_time,
                    "progress": current.get("progress") or {},
                })

            if status == "succeeded":
                final_node = await self._scene("GET", f"/projects/{pid}/nodes/{nid}?ep=1")
                video_url = (
                    (final_node.get("result") or {}).get("video")
                    or final_node.get("video_url")
                    or (current.get("result") or {}).get("video")
                )
                if not video_url:
                    raise YesAndError(500, "Job succeeded, but no video URL was returned.")
                return GenerationResult(
                    node_id=nid,
                    job_id=job_id,
                    video_url=video_url,
                    credits=credits,
                    model=model,
                    raw_node=final_node,
                )

            if status in ("failed", "canceled", "cancelled", "error"):
                err_msg = (
                    current.get("error")
                    or (current.get("result") or {}).get("error")
                    or f"Generation {status}"
                )
                raise YesAndError(500, str(err_msg))

        raise YesAndError(504, "Video generation timed out.")

    async def download_file(self, url: str, dest: Path) -> Path:
        """Download a generated video file to local disk."""
        http = await self._ensure_http()
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with http.get(url) as resp:
            if resp.status >= 400:
                raise YesAndError(resp.status, f"Failed to download video from {url}")
            with dest.open("wb") as f:
                async for chunk in resp.content.iter_chunked(65536):
                    f.write(chunk)
        return dest
