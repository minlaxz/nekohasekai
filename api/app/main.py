import inspect
import logging
import os
import urllib.parse
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any, Callable, Dict, Type, Union

import anyio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, Query
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import Request
from fastapi.responses import JSONResponse, Response, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import activity, auth, disconnect, lifecycle, utils
from .connections import LiveConnections
from .routes.ssm import router as ssm_router
from .ssm_api import SsmUnavailable
from .status import LiveStatus
from .utils import (
    MeshOptions, MeshValidationError, build_profile, load_template, mesh_defaults, parse_host_aliases,
    parse_mesh_exit_node, parse_mesh_routes, profile_url,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
# Use only aggregate audit logs for connection control. Uvicorn includes
# the client address and query string, and HTTPX logs upstream SSM URLs.
CONTROL_PATHS = ("/ssm/disconnect", "/ssm/disable", "/ssm/expiry", "/ssm/delete")
logging.getLogger("uvicorn.access").addFilter(lambda record: not any(p in record.getMessage() for p in CONTROL_PATHS))
logging.getLogger("httpx").setLevel(logging.WARNING)


async def not_found(request: Request, exc: Any) -> Response:
    logging.info(f"404 Error: {exc}")
    return JSONResponse(
        status_code=404,
        headers={"Cache-Control": "no-store"},
        content={"message": "The resource you are looking for is not found."},
    )


async def internal_error(request: Request, exc: Exception) -> Response:
    logging.exception(f"500 Error: {exc}")
    return JSONResponse(
        status_code=500,
        content={"message": "Nice! server error occurred."},
    )


async def request_error(request: Request, exc: RequestValidationError | HTTPException) -> Response:
    if request.url.path in CONTROL_PATHS:
        # Never echo or log submitted tokens or rejected connection details.
        if isinstance(exc, RequestValidationError):
            action = request.url.path.rsplit("/", 1)[-1]
            exc = HTTPException(400, f"Invalid {action} request")
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
    if isinstance(exc, HTTPException):
        return await http_exception_handler(request, exc)
    return await validation_error(request, exc)


async def validation_error(request: Request, exc: RequestValidationError) -> Response:
    # FastAPI's error repr includes the original input, which may be a credential.
    if all(error["loc"][0] == "query" for error in exc.errors()):
        message = "; ".join(f"{error['loc'][-1]}: {error['msg']}" for error in exc.errors())
    else:
        message = str(exc)
    logging.info("400 Error: %s", message)
    return JSONResponse(
        status_code=400,
        content={"message": message},
    )


async def ssm_unavailable(request: Request, exc: SsmUnavailable) -> Response:
    logging.error(f"502 Error: ssm-api: {exc}")
    return JSONResponse(status_code=502, content={"detail": f"ssm-api error: {exc}"})


async def invalid_field(request: Request, exc: lifecycle.InvalidField) -> Response:
    """A 400 naming the bad form field, the same body as request validation gives."""
    detail = {"loc": ["body", exc.field], "msg": exc.msg, "type": "value_error.invalid"}
    return await validation_error(request, RequestValidationError([detail]))


def _detail_handler(status: int, detail: Callable[[Any], Any]) -> Callable[[Request, Any], Any]:
    """A handler answering `{"detail": detail(exc)}` with `status`."""

    async def handler(request: Request, exc: Exception) -> Response:
        return JSONResponse(status_code=status, content={"detail": detail(exc)}, headers={"Cache-Control": "no-store"})

    return handler


exceptions: Dict[Union[int, Type[Exception]], Callable[[Request, Any], Any]] = {
    auth.BrowserSignInRequired: auth.sign_in_required,
    404: not_found,
    Exception: internal_error,
    RequestValidationError: request_error,
    HTTPException: request_error,
    SsmUnavailable: ssm_unavailable,
    # Lifecycle domain errors (app/lifecycle.py), with the bodies HTTPException gave before.
    lifecycle.UserNotFound: not_found,
    lifecycle.StaleIdentity: _detail_handler(409, str),
    lifecycle.IdentityMismatch: _detail_handler(409, str),
    lifecycle.UserExists: _detail_handler(409, str),
    lifecycle.AdminEntry: _detail_handler(403, str),
    lifecycle.InvalidField: invalid_field,
    lifecycle.ImportRejected: _detail_handler(400, lambda exc: exc.errors),
}


SWEEP_SECONDS = 60


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Run once at startup
    if not os.getenv("APP_ADMIN_PASSWORD"):
        logging.critical("APP_ADMIN_PASSWORD is not set: every /ssm request will be refused")
    observer = activity.LastActivity(lifecycle.now) if activity.enabled() else None
    app.state.activity = observer
    app.state.status = LiveStatus()
    live = app.state.connections = LiveConnections(observer)

    async def sweep(*, startup: bool = False) -> None:
        try:
            decisions = await lifecycle.reconcile(startup=startup)
            live.control.recover(decisions, control_enabled=disconnect.enabled())
        except Exception:
            logging.getLogger(__name__).warning("Reconciliation incomplete: could not check stored access")

    await sweep(startup=True)
    # Expiry enforcement (ADR 0003): ssm-api mirrors the User records every minute.
    scheduler = AsyncIOScheduler()
    if observer:
        scheduler.add_job(observer.observe, "interval", seconds=activity.INTERVAL, next_run_time=datetime.now(UTC))  # type: ignore
    scheduler.add_job(sweep, "interval", seconds=SWEEP_SECONDS)  # type: ignore
    scheduler.start()  # type: ignore

    try:
        yield
    finally:
        scheduler.shutdown()  # type: ignore
        await app.state.connections.close()
        await app.state.status.close()
        if observer:
            observer.flush()
        del app.state.activity


app = FastAPI(
    title="nekohasekai API",
    description=(
        "Hands out per-user sing-box profiles and manages Managed users. "
        "Admin routes under `/ssm` need HTTP Basic (`APP_ADMIN_USER` / `APP_ADMIN_PASSWORD`). "
        "See docs/api.md in the repo for the integration flow."
    ),
    # No public schema: it would tell a prober what `/` (a fake nginx page) hides.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    exception_handlers=exceptions,
    lifespan=lifespan,
)
app.mount("/ssm/assets", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "../static/admin")), name="admin-assets")
app.include_router(auth.router, prefix="/ssm")
app.include_router(ssm_router, prefix="/ssm")


origins = [
    "http://localhost",
    "http://localhost:8080",
]
APP_HOST = os.getenv("APP_HOST", "")
if APP_HOST:
    origins.append(f"https://{APP_HOST}")
else:
    logging.critical("APP_HOST is not set in environment variables!")
    # exit(1)
origins += [o.strip() for o in os.getenv("APP_CORS_ORIGINS", "").split(",") if o.strip()]


app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# class User(BaseModel):
#     j: str
#     k: str

templates = Jinja2Templates(directory="templates")


@app.get("/")
def read_root(request: Request):
    """_Nginx Default Page_

    Returns:
        _TemplateResponse: _nginx default page_
    """
    return templates.TemplateResponse(request, "index.html")


def verify_user(username: str, psk: str, *, delivery: lifecycle.ProfileDelivery | None = None) -> dict:
    try:
        return anyio.from_thread.run(
            lifecycle.profile_record, username, psk, utils.APP_DEFAULT_QUOTA_IN_BYTES, delivery,
        )
    except (lifecycle.UserNotFound, lifecycle.IdentityMismatch, lifecycle.StaleIdentity, ValueError, SsmUnavailable):
        raise HTTPException(status_code=400, detail="User verification failed or quota exceeded.") from None


@contextmanager
def authorized_profile(username: str, psk: str, *, mark_fetch: bool = False) -> Iterator[dict]:
    """Recheck after rendering without holding the membership lock across rule downloads."""
    user = verify_user(username, psk)
    ref = user.get("identity_ref")
    try:
        yield user
    except HTTPException:
        # A validation error can disclose saved Mesh settings too.
        verify_user(username, psk, delivery=lifecycle.ProfileDelivery(ref, mark_fetch=False))
        raise
    else:
        verify_user(username, psk, delivery=lifecycle.ProfileDelivery(ref, mark_fetch=mark_fetch))


@app.get(
    "/c",
    response_class=JSONResponse,
    tags=["profile"],
    summary="Profile config",
    description=(
        "Full sing-box client config for one user. `j` username, `k` PSK (both required, "
        "checked against ssm-api). Other params override the `APP_DEFAULT_*` values; "
        "`r4` is an optional User rule set URL; `r6` the WARP rule set URL (turns WARP on for a user with a WARP key); "
        "`rr.ip_cidr` an optional User IP list (comma-separated bare IPv4 addresses). "
        "`ts.*` configures the Mesh endpoint and client routing. Repeat `ts.via` once per IPv4 host alias. "
        "A nonempty alias list requires a Mesh key, "
        "route acceptance and no selected exit node."
    ),
)
def read_config(
    request: Request,
    # User authentication
    j: str = "",  # Required
    k: str = "",  # Required
    # Common options
    ll: str = "",
    # DNS options
    dh: str = os.getenv("APP_DEFAULT_DNS_HOST", ""),
    dn: str = os.getenv("APP_DEFAULT_DNS_SNI", ""),
    dp: str = os.getenv("APP_DEFAULT_DNS_PATH", ""),
    dd: str = os.getenv("APP_DEFAULT_DNS_DETOUR", ""),
    df: str = os.getenv("APP_DEFAULT_DNS_FINAL", ""),
    dr: str = os.getenv("APP_DEFAULT_DNS_RESOLVER", ""),
    # User rule set URL (optional)
    r4: str = "",
    # WARP rule set URL (optional, turns WARP on for a user with a WARP key)
    r6: str = "",
    # HTTP client for rule set downloads.
    rd: str = "proxy",
    # User IP list: comma-separated bare IPv4 addresses (optional)
    rr_ip_cidr: list[str] = Query(default=[], alias="rr.ip_cidr"),
    ts_via: list[str] = Query(default=[], alias="ts.via"),
    ts_ephemeral: bool = Query(False, alias="ts.ephemeral"),
    ts_hostname: str = Query("", alias="ts.hostname"),
    ts_accept_routes: bool = Query(False, alias="ts.accept_routes"),
    ts_exit_node: str = Query("", alias="ts.exit_node"),
    ts_exit_node_allow_lan_access: bool = Query(False, alias="ts.exit_node_allow_lan_access"),
    ts_advertise_routes: list[str] = Query(default=[], alias="ts.advertise_routes"),
    ts_advertise_exit_node: bool = Query(False, alias="ts.advertise_exit_node"),
) -> JSONResponse:

    # Nothing to check if `j` and `k` aren't provided.
    if not j or not k:
        raise RequestValidationError([
            {
                "loc": ["query", "j" if not j else "k"],
                "msg": "field required",
                "type": "value_error.missing",
            }
        ])

    # `r` was renamed; dropping it silently would lose the user's proxied domains.
    if "r" in request.query_params:
        raise RequestValidationError([
            {
                "loc": ["query", "r"],
                "msg": "renamed to 'r4'",
                "type": "value_error.invalid",
            }
        ])

    # A dropped field would look like a working profile with the requested route missing.
    for param in request.query_params:
        if param.startswith("ts.") and param != "ts.via" and param[3:] not in MeshOptions.__annotations__:
            raise HTTPException(status_code=400, detail=f"{param}: unknown Mesh field")
        if param.startswith("rr.") and param != "rr.ip_cidr":
            raise RequestValidationError([
                {
                    "loc": ["query", param],
                    "msg": "unknown route rule field",
                    "type": "value_error.invalid",
                }
            ])

    # Omitted fields inherit the user's defaults. Explicit false and empty values override them.
    mesh_options: MeshOptions = {
        "ephemeral": ts_ephemeral,
        "hostname": ts_hostname.strip(),
        "exit_node_allow_lan_access": ts_exit_node_allow_lan_access,
    }
    if "ts.accept_routes" in request.query_params:
        mesh_options["accept_routes"] = ts_accept_routes
    if "ts.advertise_exit_node" in request.query_params:
        mesh_options["advertise_exit_node"] = ts_advertise_exit_node
    try:
        via = parse_host_aliases(ts_via)
        if "ts.exit_node" in request.query_params:
            mesh_options["exit_node"] = parse_mesh_exit_node(ts_exit_node, ts_advertise_exit_node)
        if "ts.advertise_routes" in request.query_params:
            mesh_options["advertise_routes"] = parse_mesh_routes(ts_advertise_routes)
    except MeshValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.public_message) from None

    if not dp.startswith("/"):
        raise RequestValidationError([
            {
                "loc": ["query", "dp"],
                "msg": "must start with '/'",
                "type": "value_error.invalid",
            }
        ])

    real_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.headers.get("x-real-ip")
        or (request.client.host if request.client else None),
    )
    logging.info(f"Received request: {j}-{real_ip}")

    with authorized_profile(j, k, mark_fetch=True) as user:
        config = build_profile(
            load_template(),
            user,
            username=j,  # Required
            psk=k,  # Required
            log_level=ll or utils.default_log_level(user),
            dns_host=dh,
            dns_sni=dn,
            dns_path=dp,
            dns_detour=dd,
            dns_final=df,
            dns_resolver=dr,
            rules_url=r4,
            rules_detour=rd,
            rules_v6_url=r6,
            user_ips=",".join(rr_ip_cidr),
            mesh_options=mesh_options,
            via=via,
        )
        return JSONResponse(config)


@app.get(
    "/i",
    response_class=HTMLResponse,
    tags=["profile"],
    summary="Profile import page",
    description="Wraps the `/c` URL for `j`/`k` in a `sing-box://import-remote-profile` link. Unknown params (e.g. `p`/`v` from old links) are ignored.",
)
def read_user(request: Request, j: str = "", k: str = ""):
    url = profile_url(APP_HOST, "/c", j, k)
    encoded_url = f"sing-box://import-remote-profile?url={urllib.parse.quote(url)}#{urllib.parse.quote(j)}"
    return templates.TemplateResponse(
        request, "render.html", {"j": j, "k": k, "encoded_url": encoded_url}
    )


@app.get("/help", response_class=HTMLResponse)
def read_help(request: Request, j: str = "", k: str = ""):
    """Help page: every `/c` param with its meaning and default. Valid `j`/`k`
    only; anyone else gets the same 404 as an unknown path."""
    defaults = {
        name: p.default
        for name, p in inspect.signature(read_config).parameters.items()
        if name not in ("request", "j", "k")
    }
    config_url = f"https://{APP_HOST}/c?" + urllib.parse.urlencode({"j": j, "k": k})
    try:
        with authorized_profile(j, k) as user:
            defaults["ll"] = utils.default_log_level(user)
            return templates.TemplateResponse(request, "help.html", {
                "log_levels": lifecycle.LOG_LEVELS,
                "defaults": defaults, "mesh": mesh_defaults(user), "config_url": config_url,
                "via": user.get("ts_via", []), "has_mesh_key": bool(user.get("ts_auth_key")),
            })
    except HTTPException:
        raise HTTPException(status_code=404) from None
