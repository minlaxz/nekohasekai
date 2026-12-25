import hmac
import os
import secrets
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from httpx import URL

from app import store

router = APIRouter()
templates = Jinja2Templates(directory="templates")
_basic = HTTPBasic(auto_error=False)
COOKIE = "neko_admin"
SESSION_SECONDS = 8 * 60 * 60
OVERVIEW = "/ssm/server/v1/users"


def valid_credentials(username: str, password: str) -> bool:
    expected = os.getenv("APP_ADMIN_PASSWORD", "")
    user_ok = secrets.compare_digest(username.encode(), os.getenv("APP_ADMIN_USER", "admin").encode())
    password_ok = secrets.compare_digest(password.encode(), expected.encode())
    return bool(expected) and user_ok and password_ok


def session_id(token: str) -> str:
    # Bind the opaque cookie to the current Admin credential without storing the cookie itself.
    username = os.getenv("APP_ADMIN_USER", "admin")
    password = os.getenv("APP_ADMIN_PASSWORD", "")
    return hmac.new(password.encode(), f"{username}\0{token}".encode(), "sha256").hexdigest()


def same_origin(request: Request, public_host: str) -> bool:
    expected = str(URL(f"https://{public_host}")) if public_host else str(request.base_url).rstrip("/")
    return request.headers.get("origin", expected) == expected and request.headers.get(
        "sec-fetch-site"
    ) not in {"cross-site", "same-site"}


def check_browser_request(request: Request) -> None:
    if not same_origin(request, os.getenv("APP_HOST", "")) or (
        not request.headers.get("origin") and request.headers.get("sec-fetch-site") != "same-origin"
    ):
        raise HTTPException(403, "Admin sessions require a same-origin request")


def destination_for(path: str) -> str:
    return path if path in {"/ssm/form", "/ssm/export"} else OVERVIEW


class BrowserSignInRequired(Exception):
    pass


def sign_in_required(request: Request, exc: BrowserSignInRequired):
    return login_page(request, destination=destination_for(request.url.path), status=401)


def require_admin(request: Request, creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if creds and valid_credentials(creds.username, creds.password):
        return
    token = request.cookies.get(COOKIE)
    if not creds and token and os.getenv("APP_ADMIN_PASSWORD") and store.session_valid(session_id(token), int(time.time())):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            check_browser_request(request)
        request.state.browser_session = True
        return
    if "text/html" in request.headers.get("accept", ""):
        raise BrowserSignInRequired()
    raise HTTPException(401, "Admin credential required", headers={"WWW-Authenticate": "Basic"})


def login_page(request: Request, destination: str, status=200, error=None, username=""):
    return templates.TemplateResponse(
        request, "admin/login.html",
        {"destination": destination, "error": error, "username": username},
        status_code=status, headers={"Cache-Control": "no-store"},
    )


@router.get("/login", include_in_schema=False)
def login(request: Request):
    return login_page(request, OVERVIEW)


@router.post("/login", include_in_schema=False)
def sign_in(request: Request, username: Annotated[str, Form()], password: Annotated[str, Form()],
            destination: Annotated[str, Form()] = OVERVIEW):
    check_browser_request(request)
    target = destination_for(destination)
    if not valid_credentials(username, password):
        return login_page(request, target, 401, "Username or password is incorrect.", username)
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    store.start_session(session_id(token), now, now + SESSION_SECONDS)
    response = RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
    response.set_cookie(COOKIE, token, path="/ssm", max_age=SESSION_SECONDS,
                        secure=True, httponly=True, samesite="strict")
    return response


@router.post("/logout", include_in_schema=False)
def sign_out(request: Request):
    check_browser_request(request)
    token = request.cookies.get(COOKIE)
    if token:
        store.end_session(session_id(token))
    response = RedirectResponse("/ssm/login", status_code=303, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE, path="/ssm", secure=True, httponly=True, samesite="strict")
    return response
