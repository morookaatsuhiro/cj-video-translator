"""Private ASGI entry point for the persistent cloud worker."""

import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from cjvmt.config import Settings
from cjvmt.demo import create_app

HOST = os.environ["CJVMT_WORKER_HOST"]
LOGIN_URL = f"https://{os.environ['CJVMT_PORTAL_HOST']}/"
SIGNING_KEY = os.environ["CJVMT_SIGNING_KEY"].encode()
COOKIE = "__Host-cjvmt_session"
LIFETIME = 12 * 60 * 60
used_grants = {}

settings = Settings.load()
settings.values["paths"]["results"] = "/mnt/cjvmt-results/jobs"
studio = create_app(settings, panel="live", backend_name="openai_compat")


def signature(purpose, value):
    message = f"{purpose}\n{HOST}\n{value}".encode()
    return hmac.new(SIGNING_KEY, message, hashlib.sha256).hexdigest()


def valid(token, purpose, max_age):
    if len(token) > 150:
        return False
    fields = token.split(".")
    if len(fields) != 3:
        return False
    expiry, nonce, mac = fields
    return (
        expiry.isascii() and expiry.isdecimal() and len(expiry) <= 12
        and time.time() < int(expiry) <= time.time() + max_age + 5
        and len(nonce) == 32 and nonce.isascii() and mac.isascii()
        and hmac.compare_digest(mac, signature(purpose, f"{expiry}.{nonce}"))
    )


async def redeem(request):
    # A short POST keeps the bearer grant out of URLs and referrer headers.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 512:
            return PlainTextResponse("授权信息过长", 413)
        body.extend(chunk)
    token = parse_qs(body.decode("ascii", "ignore")).get("grant", [""])[0]
    now = time.time()
    for grant in [key for key, expiry in used_grants.items() if expiry <= now]:
        del used_grants[grant]
    if not valid(token, "grant", 60) or token in used_grants:
        return PlainTextResponse("授权已失效，请从私人入口重新登录。", 403)
    used_grants[token] = int(token.split(".", 1)[0])
    value = f"{int(now) + LIFETIME}.{secrets.token_hex(16)}"
    response = RedirectResponse("/", 303)
    response.set_cookie(COOKIE, f"{value}.{signature('session', value)}", max_age=LIFETIME,
                        secure=True, httponly=True, samesite="lax", path="/")
    return response


async def app(scope, receive, send):
    kind = scope["type"]
    if kind not in {"http", "websocket"}:
        return await studio(scope, receive, send)
    connection = HTTPConnection(scope)
    path = scope["path"]
    method = scope.get("method")
    origin = connection.headers.get("origin")
    if kind == "http" and path == "/__health" and method == "GET":
        response = Response(status_code=204, headers={"X-CJVMT-Worker": "ready"})
    elif kind == "http" and path == "/__access" and method == "POST":
        response = await redeem(Request(scope, receive))
    elif not valid(connection.cookies.get(COOKIE, ""), "session", LIFETIME):
        if kind == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        if path == "/" and method in {"GET", "HEAD"}:
            response = RedirectResponse(LOGIN_URL, 303)
        else:
            response = PlainTextResponse("请从私人入口登录。", 401)
    elif (kind == "websocket" or method not in {"GET", "HEAD", "OPTIONS"}) and origin and origin != f"https://{HOST}":
        if kind == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        response = PlainTextResponse("访问来源无效。", 403)
    else:
        # Enforce private caching on video ranges, downloads and every API response.
        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message["headers"] if k.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"private, no-store"),
                                                   (b"referrer-policy", b"no-referrer")]}
            await send(message)
        return await studio(scope, receive, private_send)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return await response(scope, receive, send)
