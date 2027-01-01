import os
from dataclasses import replace
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional

from app import disconnect, identity, lifecycle, store, usage
from app.activity import LastActivity
from app.activity import enabled as activity_enabled
from app.auth import check_browser_request, require_admin, same_origin
from app.ssm_api import SsmUnavailable
from app.status import Snapshot
from app.utils import MeshValidationError, default_log_level, mesh_defaults, profile_url
from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.requests import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError

router = APIRouter(dependencies=[Depends(require_admin)], tags=["admin"])

APP_HOST: str = os.getenv("APP_HOST", "")  # main.py logs when it is unset

templates = Jinja2Templates(directory="templates")


def _ago(iso: Optional[str]) -> str:
    if not iso:
        return "never"
    s = int((lifecycle.now() - datetime.fromisoformat(iso)).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit} ago"
    return "just now"


templates.env.filters["ago"] = _ago


def utc_input(iso: Optional[str]) -> str:
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M") if dt.tzinfo else iso[:16]


templates.env.filters["utc_input"] = utc_input

# Invalid names and months fail request validation and surface through main.py's 400 handler.
Username = Annotated[str, Form(pattern=lifecycle.USERNAME_PATTERN)]
IdentityRef = Annotated[str | None, Form()]
Months = Annotated[int, Form(ge=lifecycle.CREATE_MONTHS[0], le=lifecycle.CREATE_MONTHS[1])]
RenewMonths = Annotated[int, Form(ge=lifecycle.RENEW_MONTHS[0], le=lifecycle.RENEW_MONTHS[1])]


class CreatedUser(BaseModel):
    username: str
    uPSK: str
    expires_at: str
    import_url: str
    config_url: str


class RenewedUser(BaseModel):
    username: str
    expires_at: str


class ExpirySet(BaseModel):
    username: str
    expires_at: Optional[str]  # null = never expires


class DeletedUser(BaseModel):
    deleted: str | None
    superseded: bool = False
    authentication: lifecycle.Authentication
    termination: disconnect.Result


class DisabledSet(BaseModel):
    username: str
    disabled: bool


class RevocationReport(DisabledSet):
    expires_at: str | None = None
    authentication: lifecycle.Authentication
    termination: disconnect.Result
    superseded: bool = False
    retry: str | None = None


class Stats(BaseModel):
    users: List[Dict[str, Any]]


def wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


# --- Stats ------------------------------------------------------------------


def format_bytes(v: int) -> str:
    if v >= 1 << 30:
        return f"{v / (1 << 30):.2f} GB"
    elif v >= 1 << 20:
        return f"{v / (1 << 20):.2f} MB"
    elif v >= 1 << 10:
        return f"{v / (1 << 10):.2f} KB"
    return f"{v} B"


def format_packets(v: int) -> str:
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f} M"
    elif v >= 1_000:
        return f"{v / 1_000:.2f} K"
    return str(v)


templates.env.filters["bytes"] = format_bytes


def overview(rows: list[dict]) -> dict:
    access = {"Active": 0, "Expired": 0, "Disabled": 0}
    traffic = []
    tcp = udp = total = 0
    for index, user in enumerate(rows, start=1):
        state = "Disabled" if user["disabled"] else "Expired" if user["expired"] else "Active"
        access[state] += 1
        if state != "Active":
            continue
        down = user.get("downlinkBytes") or 0
        up = user.get("uplinkBytes") or 0
        total += down + up
        tcp += user.get("tcpSessions") or 0
        udp += user.get("udpSessions") or 0
        if down or up:
            traffic.append(dict(name=user["username"], index=index, down=down, up=up, total=down + up))
    traffic.sort(key=lambda bar: bar["total"], reverse=True)
    return dict(access=access, traffic=traffic[:8], total=total, tcp=tcp, udp=udp)


async def get_stats() -> List[Dict[str, Any]]:
    """ssm-api's per-user traffic, busiest first, with each user's SSM key and human-readable counters."""
    stats_data = await usage.stats()
    stats_data.sort(key=lambda x: x.get("downlinkBytes", 0), reverse=True)

    for row in stats_data:
        extra = {}
        for k, v in row.items():
            if k.endswith("Bytes"):
                extra[k + "Human"] = format_bytes(v)
            elif k.endswith("Packets"):
                extra[k + "Human"] = format_packets(v)
        row.update(extra)
    return stats_data


@router.get(
    "/server/v1/users",
    response_model=Stats,
    summary="Per-user traffic stats",
    description=(
        "HTML table for browsers; JSON with `Accept: application/json`. Every row carries "
        "`expires_at` (null = never), `expired`, `disabled`, `last_fetch` and `last_activity` (null = no observation); Expired and Disabled users are listed from "
        "their User records with no traffic."
    ),
)
async def proxy_server_users(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    stats: List[Dict[str, Any]] = await get_stats()
    now = lifecycle.now()
    by_name = {u["name"]: u for u in store.records()}
    activity: LastActivity | None = getattr(request.app.state, "activity", None)
    show_activity = activity is not None and same_origin(request, APP_HOST)
    seen = set()
    for row in stats:
        name = row["username"]
        entry = by_name.get(name, {})
        if row.pop("has_counters", False):
            seen.add(name)
        if row["identity"] == "Identity mismatch":
            by_name[name] = {"admin": entry["admin"]}
        elif row["identity"] == "Missing from SSM" and lifecycle.is_out(entry, now):
            row.update(identity="Inactive", uPSK=entry["password"])
        row["expires_at"] = entry.get("expires_at")
        row["expired"] = lifecycle.is_expired(entry, now)
        row["disabled"] = bool(entry.get("disabled"))
        row["last_fetch"] = entry.get("last_fetch")
        row["last_activity"] = activity.view(row, entry) if activity and show_activity else None
    if wants_html(request):
        for name, entry in by_name.items():
            if APP_HOST and entry.get("password"):
                entry["import_url"] = profile_url(APP_HOST, "/i", name, entry["password"])
        return templates.TemplateResponse(
            request, "users.html",
            {"users": stats, "entries": by_name, "counter_names": seen, "overview": overview(stats),
             "log_levels": lifecycle.LOG_LEVELS, "default_log_level": default_log_level(),
             "as_of": now, "directory_ref": identity.directory_ref(stats), "show_connections": activity_enabled(),
             "show_activity": show_activity},
            headers={"Cache-Control": "no-store"},
        )
    return {"users": stats}


def require_same_origin(request: Request) -> None:
    if not same_origin(request, APP_HOST):
        raise HTTPException(status_code=403, detail="Admin actions require a same-origin request")


@router.get("/status", summary="Live sing-box status")
async def instance_status(request: Request, response: Response) -> Snapshot:
    if getattr(request.state, "browser_session", False):
        check_browser_request(request)
    else:
        require_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    users = request.app.state.connections.view()
    if users.disconnect_tokens and not disconnect.enabled():
        users = replace(users, disconnect_tokens={})
    activity: LastActivity | None = request.app.state.activity
    if activity:
        users = replace(users, last_activity=activity.snapshot())
    return replace(request.app.state.status.view(), user_connections=users)


class DisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=256)
    identity_ref: str = Field(min_length=1, max_length=64)
    token: str = Field(min_length=1, max_length=64)


@router.post("/disconnect", summary="Disconnect one Managed user's observed connections")
async def disconnect_user(request: Request, response: Response, action: DisconnectRequest):
    require_same_origin(request)
    if request.query_params:
        raise HTTPException(400, "Invalid disconnect request")
    response.headers["Cache-Control"] = "no-store"
    result = await request.app.state.connections.control.run(action.username, action.identity_ref, action.token)
    response.status_code = {
        "no_targets": 200, "gone": 200, "partial": 200, "failed": 200, "unverified": 200,
        "unavailable": 503, "busy": 429, "stale": 409, "protected": 403,
    }[result.result]
    return result


@router.post("/reset-usage", summary="Reset one live Managed user's upload and download usage")
async def reset_usage(request: Request, username: Annotated[str, Form(min_length=1)], identity_ref: IdentityRef = None):
    require_same_origin(request)
    await lifecycle.reset_usage(username, identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return {"username": username}


@router.post("/reset-all-usage", summary="Reset upload and download usage for all live users")
async def reset_all_usage(request: Request, directory_ref: IdentityRef = None):
    require_same_origin(request)
    count = await lifecycle.reset_all_usage(directory_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return {"reset": count}


# --- ssm-api and User records -------------------------------------------------


# --- User export ------------------------------------------------------------


@router.get(
    "/export",
    summary="User export",
    description=(
        f"One row per user with columns `{','.join(lifecycle.CSV_FIELDS)}`. "
        "Contains PSKs and WARP keys in plain text. Excludes Mesh settings, Last fetch and Last activity."
    ),
)
async def export_users():
    return Response(
        lifecycle.export_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="users.csv"', "Cache-Control": "no-store"},
    )


# --- User import ------------------------------------------------------------


class ImportedUsers(BaseModel):
    added: List[str]


@router.post(
    "/import",
    response_model=ImportedUsers,
    summary="User import",
    description=(
        "Upload a CSV in the User export format as multipart `file`. Remove all Mesh columns, even if blank. "
        "Set Mesh keys and routing separately after import. Import only adds users. "
        "Any bad row or any name or PSK already in the store rejects the whole file with "
        "`400 {\"detail\": [\"row N: reason\", ...]}` (the header is row 1). On success every row is added in one "
        "transaction and live users reach ssm-api before the response returns. Browser form submits are "
        "redirected to the stats page."
    ),
    responses={400: {"description": "Bad file; nothing added"}},
)
async def import_users(request: Request, file: UploadFile):
    try:
        text = (await file.read()).decode("utf-8-sig")  # -sig: spreadsheet apps prepend a BOM
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail=["row 1: file is not UTF-8 text"])
    added = await lifecycle.import_csv(text)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return ImportedUsers(added=added)


# --- Admin routes -----------------------------------------------------------


@router.get("/form", include_in_schema=False)
async def get_form(request: Request):
    return templates.TemplateResponse(
        request, "form.html", {"pattern": lifecycle.USERNAME_PATTERN, "records": store.records()},
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/create",
    response_model=CreatedUser,
    summary="Create a Managed user",
    description=(
        "Form-encoded `username`, optional `months` (0 to 6, default 0); the PSK is generated. "
        "Expiry is now plus `months` calendar months plus a 3-day Trial period. "
        "HTML result page for browsers; JSON with `Accept: application/json`. "
        "409 if the username already exists (delete first to rotate the PSK)."
    ),
    responses={400: {"description": "Invalid username or months"}, 409: {"description": "Username exists"}},
)
async def create_user(request: Request, username: Username, months: Months = 0):
    entry = await lifecycle.create(username, months)
    psk, expires_at = entry["password"], entry["expires_at"]
    import_url = profile_url(APP_HOST, "/i", username, psk)
    config_url = profile_url(APP_HOST, "/c", username, psk)
    if wants_html(request):
        return templates.TemplateResponse(
            request,
            "form.html",
            {"import_url": import_url, "config_url": config_url, "expires_at": expires_at},
            headers={"Cache-Control": "no-store"},
        )
    return CreatedUser(
        username=username, uPSK=psk, expires_at=expires_at, import_url=import_url, config_url=config_url
    )


@router.post(
    "/renew",
    response_model=RenewedUser,
    summary="Renew a Managed user",
    description=(
        "Form-encoded `username` and `months` (1 to 6). Pushes Expiry forward by that many calendar months, "
        "counted from the current Expiry, or from now if the user is expired or has no Expiry. No Trial period. "
        "An Expired user is put back into ssm-api with the same PSK. 404 if the user has no User record."
    ),
    responses={400: {"description": "Invalid username or months"}, 404: {"description": "Unknown username"}},
)
async def renew_user(
    request: Request, months: RenewMonths,
    username: Annotated[str | None, Form(pattern=lifecycle.USERNAME_PATTERN)] = None,
    identity_ref: IdentityRef = None,
):
    if not username:
        if not identity_ref:
            raise lifecycle.InvalidField("username", "required")
        username = next((u["name"] for u in store.records() if u["identity_ref"] == identity_ref), "")
        if not username:
            raise lifecycle.StaleIdentity()
    entry = await lifecycle.renew(username, months, identity_ref)
    if wants_html(request):
        return templates.TemplateResponse(
            request, "form.html", {"renewed": {"username": username, "expires_at": entry["expires_at"]}}
        )
    return RenewedUser(username=username, expires_at=entry["expires_at"])


@router.post(
    "/expiry",
    response_model=RevocationReport | ExpirySet,
    response_model_exclude_unset=True,
    summary="Set a Managed user's Expiry",
    description="Set an ISO 8601 instant (UTC by default) or clear it. Report enforcement when already expired.",
    responses={400: {"description": "Invalid username or expires_at"}, 404: {"description": "Unknown username"},
               409: {"description": "Identity or policy changed"}, 502: {"model": RevocationReport}},
)
async def set_expiry(request: Request, response: Response, username: Username,
                     expires_at: Annotated[str, Form()] = "", identity_ref: IdentityRef = None,
                     retry: Annotated[str | None, Form()] = None):
    require_same_origin(request)
    entry = await lifecycle.set_expiry(username, expires_at, identity_ref, retry)
    if isinstance(entry, lifecycle.Revocation):
        return await _revocation_report(request, response, entry)
    response.headers["Cache-Control"] = "no-store"
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return ExpirySet(username=username, expires_at=entry["expires_at"])


@router.post("/log-level", summary="Set or clear a Managed user's client log level")
async def set_log_level(
    request: Request, username: Username, log_level: Annotated[str, Form()] = "", identity_ref: IdentityRef = None,
):
    require_same_origin(request)
    entry = lifecycle.set_log_level(username, log_level, identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return {"username": username, "log_level": entry["log_level"]}


@router.post("/local-loopback", summary="Set local TCP loopback for a Managed user")
async def set_local_loopback(
    request: Request, username: Username, local_loopback: Annotated[Literal["true", "false"], Form()],
    identity_ref: IdentityRef = None,
):
    require_same_origin(request)
    entry = lifecycle.set_local_loopback(username, local_loopback == "true", identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return {"username": username, "local_loopback": entry["local_loopback"]}


class WarpSet(BaseModel):
    username: str
    warp_key: Optional[str]  # null = no WARP key
    warp_ipv6: Optional[str]


@router.post(
    "/warp",
    response_model=WarpSet,
    summary="Set a Managed user's WARP key",
    description=(
        "Form-encoded `username`, `warp_key` (WireGuard private key, base64 of 32 bytes) and `warp_ipv6` "
        "(the WARP account's IPv6 address, bare or `/128`; stored with `/128`). Both or neither: both empty "
        "clears the WARP key. The user's next Profile config uses it. Admin entries allowed. "
        "Browser form submits are redirected to the stats page. 404 if the user has no User record."
    ),
    responses={400: {"description": "Invalid username, key or address"}, 404: {"description": "Unknown username"}},
)
async def set_warp(
    request: Request,
    username: Username,
    warp_key: Annotated[str, Form()] = "",
    warp_ipv6: Annotated[str, Form()] = "",
    identity_ref: IdentityRef = None,
):
    entry = lifecycle.set_warp_key(username, warp_key, warp_ipv6, identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return WarpSet(username=username, warp_key=entry["warp_key"], warp_ipv6=entry["warp_ipv6"])


class MeshSet(BaseModel):
    username: str
    ts_auth_key: Optional[str]  # null = no Mesh key


@router.post(
    "/mesh",
    response_model=MeshSet,
    summary="Set a Managed user's Mesh key",
    description=(
        "Form-encoded `username` and `ts_auth_key` (a headscale pre-auth key). Spaces at the ends are trimmed; "
        "empty clears the Mesh key. Saved aliases still require a key on the next fetch. Admin entries "
        "allowed. Browser form submits are redirected to the stats page. 404 if the user has no User record."
    ),
    responses={400: {"description": "Invalid username or key"}, 404: {"description": "Unknown username"}},
)
async def set_mesh(request: Request, username: Username, ts_auth_key: Annotated[str, Form()] = "", identity_ref: IdentityRef = None):
    entry = lifecycle.set_mesh_key(username, ts_auth_key, identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return MeshSet(username=username, ts_auth_key=entry["ts_auth_key"])


class MeshRoutingForm(lifecycle.MeshRouting):
    # A misspelled option must not silently clear the user's saved defaults.
    model_config = ConfigDict(extra="forbid", alias_generator=lambda field: f"ts.{field}")
    identity_ref: str | None = Field(None, alias="identity_ref")
    username: str = Field(alias="username", pattern=lifecycle.USERNAME_PATTERN)


@router.post(
    "/mesh-routing",
    summary="Replace a Managed user's Mesh routing defaults",
    openapi_extra={"requestBody": {
        "required": True,
        "content": {
            media_type: {"schema": MeshRoutingForm.model_json_schema()}
            for media_type in ("application/x-www-form-urlencoded", "multipart/form-data")
        },
    }},
)
async def set_mesh_routing(request: Request):
    require_same_origin(request)
    # FastAPI form models can drop explicit blanks. Only omitted switches default to false.
    fields = {}
    async with request.form() as data:
        for name in data:
            values = data.getlist(name)
            fields[name] = values if name in {"ts.advertise_routes", "ts.via"} or len(values) > 1 else values[0]
    try:
        form = MeshRoutingForm.model_validate(fields)
        entry = lifecycle.set_mesh_routing(form.username, form, form.identity_ref)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field, *location = error["loc"]
        row = location[0] + 1 if field == "ts.via" and location and isinstance(location[0], int) else None
        return JSONResponse(status_code=400, content={"message": f"{field}: {error['msg']}", "field": field, "row": row})
    except MeshValidationError as exc:
        return JSONResponse(
            status_code=400, content={"message": exc.public_message, "field": exc.field, "row": exc.row}
        )
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    result = {"username": form.username, **mesh_defaults(entry), "via": entry["ts_via"]}
    if request.headers.get("X-Mesh-Fragments") == "1":
        mesh: Any = templates.get_template("admin/mesh-saved.html").module
        result["summary_html"] = mesh.summary(entry, result["advertise_routes"])
        result["saved_html"] = mesh.saved(entry, result["advertise_routes"])
    return result


@router.post("/admin", summary="Set or clear a Managed user's admin flag")
async def set_admin(request: Request, username: Username, admin: Annotated[Literal["true", "false"], Form()], identity_ref: IdentityRef = None):
    require_same_origin(request)
    entry = await lifecycle.set_admin(username, admin == "true", identity_ref)
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return {"username": username, "admin": entry["admin"]}


def _disabled_set(request: Request, entry: Dict[str, Any]):
    if wants_html(request):
        return RedirectResponse("/ssm/server/v1/users", status_code=303)
    return DisabledSet(username=entry["name"], disabled=entry["disabled"])


@router.post(
    "/disable",
    response_model=RevocationReport,
    response_model_exclude_unset=True,
    summary="Disable a Managed user",
    description="Save disabled access, check Shadowsocks authentication and report surviving connections separately.",
    responses={403: {"description": "Admin entry"}, 404: {"description": "Unknown username"},
               409: {"description": "Identity or policy changed"}, 502: {"model": RevocationReport}},
)
async def disable_user(request: Request, response: Response, username: Username, identity_ref: IdentityRef = None,
                       retry: Annotated[str | None, Form()] = None):
    require_same_origin(request)
    decision = await lifecycle.disable(username, identity_ref, retry)
    return await _revocation_report(request, response, decision)


async def _terminate(request: Request, decision: disconnect.Decision, control_enabled: bool) -> disconnect.Result:
    if result := disconnect.skipped(decision, control_enabled):
        return result
    termination, = await request.app.state.connections.control.terminate([decision])
    return termination


async def _revocation_report(request: Request, response: Response, decision: lifecycle.Revocation):
    username = decision.name
    control_enabled = disconnect.enabled()
    termination = await _terminate(request, decision, control_enabled)
    report = RevocationReport(username=username, disabled=decision.disabled,
                              authentication=decision.authentication, termination=termination)
    if decision.reason == "expiry":
        report.expires_at = decision.expires_at
    response.headers["Cache-Control"] = "no-store"
    response.status_code = {"removed": 200, "mismatch": 409}.get(decision.authentication, 502)
    if decision.cancelled.is_set():
        report.superseded = True
    elif decision.authentication in ("pending", "uncertain") or (termination.needs_retry() and control_enabled):
        report.retry = decision.token
    if wants_html(request):
        return templates.TemplateResponse(
            request, "admin/revoked.html",
            {"decision": decision, "termination": termination, "report": report},
            status_code=response.status_code, headers={"Cache-Control": "no-store"},
        )
    return report


@router.post(
    "/enable",
    response_model=DisabledSet,
    summary="Enable a Disabled user",
    description=(
        "Form-encoded `username`. Puts the user back into ssm-api with the same PSK, unless they are Expired. "
        "Repeat calls are no-ops. Browser form submits are redirected to the stats page. "
        "404 if the user has no User record."
    ),
    responses={404: {"description": "Unknown username"}},
)
async def enable_user(request: Request, username: Username, identity_ref: IdentityRef = None):
    return _disabled_set(request, await lifecycle.enable(username, identity_ref))


@router.post(
    "/delete",
    response_model=DeletedUser,
    response_model_exclude_unset=True,
    summary="Delete a Managed user",
    description="Verify removal from SSM before deleting a User record. Report connection termination separately.",
    responses={403: {"description": "Admin entry"}, 404: {"description": "Unknown username"},
               409: {"description": "Identity changed or disputed"}, 502: {"model": DeletedUser}},
)
async def delete_user(request: Request, response: Response, username: Username, identity_ref: IdentityRef = None):
    require_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    decision = None
    try:
        decision = await lifecycle.delete(username, identity_ref)
    except (SsmUnavailable, lifecycle.IdentityMismatch, lifecycle.RemovalPending) as exc:
        mismatch = isinstance(exc, lifecycle.IdentityMismatch)
        response.status_code = 409 if mismatch else 502
        pending = isinstance(exc, lifecycle.RemovalPending)
        report = DeletedUser(deleted=None, authentication="pending" if pending else "mismatch" if mismatch else "uncertain",
                             termination=disconnect.Result("not_attempted"))
        disconnect.audit(username if pending else None, "delete", report.termination, report.authentication)
    else:
        if activity := getattr(request.app.state, "activity", None):
            activity.forget(decision.ref)
        termination = await _terminate(request, decision, disconnect.enabled())
        report = DeletedUser(deleted=username, authentication="removed", termination=termination)
        if decision.cancelled.is_set():
            report.superseded = True
        response.status_code = 200
    if wants_html(request):
        return templates.TemplateResponse(
            request, "admin/revoked.html",
            {"deleting": username, "decision": decision, "termination": report.termination, "report": report},
            status_code=response.status_code, headers={"Cache-Control": "no-store"},
        )
    return report
