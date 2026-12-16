from fastapi.responses import HTMLResponse
from fastapi.exceptions import HTTPException
from fastapi import Request, Query
from fastapi.templating import Jinja2Templates
from fastapi import APIRouter, Response
from pathlib import Path

from db import Plan, Project, User
from routes.auth import SESSION_COOKIE_NAME, clear_session_cookie

_TEMPLATES_DIR = str(Path(__file__).resolve().parent.parent / "templates")
templates: Jinja2Templates | None = Jinja2Templates(directory=_TEMPLATES_DIR)

router = APIRouter()


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


async def resolve_page_user(request: Request, token: str | None) -> tuple[User | None, bool]:
    """Resolve the viewer from `?token=` or the session cookie.

    Returns `(user, invalid_cookie)` so stale cookies can be cleared without
    falling back when an explicit query token is invalid.
    """
    if token is not None:
        if not token:
            return None, False
        return await User.filter(api_key=token).first(), False

    session_key = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_key:
        return None, False

    user = await User.filter(api_key=session_key).first()
    return user, user is None


async def _user_owns_plan(plan: Plan, user: User) -> bool:
    return await Project.filter(id=plan.project_id, user_id=user.id).exists()


@router.get("/health", tags=["health"])
async def root():
    return {"status": "ok", "service": "slop-plans", "version": "0.1.0"}


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


@router.get("/dashboard", response_class=HTMLResponse, tags=["dashboard"])
async def dashboard(request: Request):
    return _require_templates().TemplateResponse(request, "dashboard.html", {"archived": False})


@router.get("/archive", response_class=HTMLResponse, tags=["dashboard"])
async def dashboard_archive(request: Request):
    return _require_templates().TemplateResponse(request, "dashboard.html", {"archived": True})


NAV_BAR = """<div style="position:fixed;top:0;left:0;right:0;z-index:9999;display:flex;align-items:center;gap:12px;padding:10px 20px;background:#11110f;border-bottom:1px solid #262622;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <a href="/dashboard" style="display:inline-flex;align-items:center;gap:8px;color:#f5f5f0;text-decoration:none;font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;padding:6px 12px;border:1px solid #4a4a44;border-radius:6px;transition:background .15s,border-color .15s;">&#8592; Dashboard</a>
  <span style="color:#8e8e87;font-size:11px;letter-spacing:.04em;text-transform:uppercase;">Plan preview</span>
</div>"""

BODY_PADDING = "<style>body{padding-top:52px!important}</style>"


def _inject_nav_bar(html: str) -> str:
    """Insert the preview nav bar right after <body> (or at the top)."""
    lower = html.lower()
    body_idx = lower.find("<body>")
    if body_idx != -1:
        insert_pos = body_idx + len("<body>")
        return html[:insert_pos] + NAV_BAR + BODY_PADDING + html[insert_pos:]
    return NAV_BAR + html


def _render_plan_html(plan: Plan, *, include_nav: bool) -> str:
    title = plan.title
    description = ""
    if plan.frontmatter:
        description = plan.frontmatter.get("description", "") or ""

    html = plan.html_content

    if "<head>" in html.lower():
        safe_title = title.replace('"', "&quot;")
        safe_desc = description.replace('"', "&quot;")
        meta_tags = f'''
  <meta property="og:title" content="{safe_title}">
  <meta property="og:description" content="{safe_desc}">
  <meta property="og:type" content="article">
  <meta name="twitter:card" content="summary">
  <meta name="twitter:title" content="{safe_title}">
  <meta name="twitter:description" content="{safe_desc}">
'''
        lower = html.lower()
        head_idx = lower.find("<head>")
        if head_idx != -1:
            insert_pos = head_idx + len("<head>")
            html = html[:insert_pos] + meta_tags + html[insert_pos:]

    if include_nav:
        html = _inject_nav_bar(html)

    return html


def _access_page_response(
    request: Request,
    *,
    mode: str,
    status_code: int,
    invalid_cookie: bool,
) -> Response:
    response = _require_templates().TemplateResponse(
        request,
        "plan_access.html",
        {"mode": mode, "is_authenticated": mode == "not_found"},
        status_code=status_code,
    )
    if invalid_cookie:
        clear_session_cookie(response, request)
    return response


@router.get("/p/{slug}", response_class=HTMLResponse, tags=["public"])
async def serve_public_plan(request: Request, slug: str, token: str | None = Query(None)):
    user, invalid_cookie = await resolve_page_user(request, token)
    plan = await Plan.filter(slug=slug, is_archived=False).first()

    if plan and (plan.is_public or (user is not None and await _user_owns_plan(plan, user))):
        # Only signed-in viewers get the preview nav bar; anonymous visitors
        # (anyone following a shared public link) see the plan unadorned.
        return HTMLResponse(content=_render_plan_html(plan, include_nav=user is not None))

    if _wants_html(request):
        mode = "not_found" if user is not None else "public_or_private_not_found"
        return _access_page_response(
            request,
            mode=mode,
            status_code=404,
            invalid_cookie=invalid_cookie,
        )

    raise HTTPException(status_code=404, detail="Plan not found")


@router.get("/plan/{slug}", response_class=HTMLResponse, tags=["plans"])
async def serve_plan(request: Request, slug: str, token: str | None = Query(None)):
    user, invalid_cookie = await resolve_page_user(request, token)
    if not user:
        if _wants_html(request):
            return _access_page_response(
                request,
                mode="auth_required",
                status_code=401,
                invalid_cookie=invalid_cookie,
            )
        raise HTTPException(status_code=401, detail="Authentication required")

    plan = await Plan.filter(slug=slug, is_archived=False).first()
    if not plan or (not plan.is_public and not await _user_owns_plan(plan, user)):
        if _wants_html(request):
            return _access_page_response(
                request,
                mode="not_found",
                status_code=404,
                invalid_cookie=False,
            )
        raise HTTPException(status_code=404, detail="Plan not found")

    return HTMLResponse(content=_render_plan_html(plan, include_nav=True))


def _require_templates() -> Jinja2Templates:
    if templates is None:
        raise HTTPException(status_code=500, detail="Templates not configured")
    return templates


@router.get("/", response_class=HTMLResponse, tags=["templates"])
@router.get("/app", response_class=HTMLResponse, tags=["templates"])
async def template_home(request: Request):
    return _require_templates().TemplateResponse(request, "index.html")
