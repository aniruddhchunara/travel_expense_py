import logging
import random
import sys
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
FRONTEND_DIR = PROJECT_ROOT / "frontend"
STATIC_DIR = FRONTEND_DIR / "static"
TEMPLATES_DIR = FRONTEND_DIR / "templates"

from backend.config import get_settings, validate_production_settings
from backend.core.telemetry import record_server_error
from backend.routes import account, admin, auth, expenses, fx, receipts, settlements, trips

logger = logging.getLogger(__name__)

settings = get_settings()
validate_production_settings(settings)
app = FastAPI(title=settings.app_name)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(auth.router)
app.include_router(account.router)
app.include_router(admin.router)
app.include_router(trips.router)
app.include_router(expenses.router)
app.include_router(settlements.router)
app.include_router(receipts.router)
app.include_router(fx.router)


_ERROR_META: dict[int, dict[str, str]] = {
    401: {
        "badge_label": "Authentication Required",
        "badge_class": "badge-amber",
        "num_class": "warn",
        "heading": "Sign in required",
        "message": "Please sign in to your TravelExpense account to view this page.",
    },
    403: {
        "badge_label": "Restricted Area",
        "badge_class": "badge-rose",
        "num_class": "danger",
        "heading": "Access denied",
        "message": "You don't have permission to view this trip or perform this action.",
    },
    404: {
        "badge_label": "Off The Map",
        "badge_class": "badge-teal",
        "num_class": "",
        "heading": "Page not found",
        "message": "We couldn't find that route on our map. The link may be outdated or mistyped.",
    },
    500: {
        "badge_label": "Server Error",
        "badge_class": "badge-rose",
        "num_class": "danger",
        "heading": "Something went wrong",
        "message": "We hit an unexpected bump on our end. Please try again in a moment.",
    },
}

_GENERIC_DETAILS = {"not found", "forbidden", "unauthorized", "internal server error"}


def _wants_json(request: Request) -> bool:
    if request.url.path.startswith("/api/"):
        return True
    if request.headers.get("hx-request", "").lower() == "true":
        return True
    accept = request.headers.get("accept", "").lower()
    if "application/json" in accept and "text/html" not in accept:
        return True
    if request.method != "GET" and "text/html" not in accept:
        return True
    return False


def _login_url_for(request: Request) -> str:
    path = request.url.path or "/trips"
    if path.startswith("/auth/"):
        return "/auth/login"
    target = f"{path}?{request.url.query}" if request.url.query else path
    return f"/auth/login?next={quote(target, safe='/')}"


def _render_error_page(request: Request, status_code: int, detail: object = None) -> HTMLResponse:
    meta = _ERROR_META.get(status_code, _ERROR_META[500])
    message = meta["message"]
    if status_code != 500 and isinstance(detail, str):
        cleaned = detail.strip()
        if cleaned and cleaned.lower() not in _GENERIC_DETAILS:
            message = cleaned
    return templates.TemplateResponse(
        request=request,
        name="error.html",
        context={
            "status_code": status_code,
            "badge_label": meta["badge_label"],
            "badge_class": meta["badge_class"],
            "num_class": meta["num_class"],
            "heading": meta["heading"],
            "message": message,
            "login_url": _login_url_for(request),
        },
        status_code=status_code,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    accept = request.headers.get("accept", "").lower()
    if (
        exc.status_code == 401
        and request.method == "GET"
        and request.url.path.startswith("/admin")
        and "text/html" in accept
        and request.headers.get("hx-request", "").lower() != "true"
    ):
        return RedirectResponse(url=_login_url_for(request), status_code=303)
    if _wants_json(request) or exc.status_code not in _ERROR_META:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )
    return _render_error_page(request, exc.status_code, exc.detail)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    record_server_error(request.url.path, type(exc).__name__)
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    if _wants_json(request):
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )
    return _render_error_page(request, 500)


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    icon_path = STATIC_DIR / "favicon.png"
    if icon_path.is_file():
        return FileResponse(
            path=icon_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(status_code=204)


@app.get("/manifest.json", include_in_schema=False)
def web_manifest() -> Response:
    p = STATIC_DIR / "manifest.json"
    if p.is_file():
        return FileResponse(path=p, media_type="application/manifest+json")
    return Response(status_code=404)


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    p = STATIC_DIR / "sw.js"
    if p.is_file():
        return FileResponse(
            path=p,
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )
    return Response(status_code=404)


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name, "env": settings.app_env}


SEVEN_WONDERS = [
    {"name": "Taj Mahal, India", "image_url": "/static/wonders/taj_mahal.jpg?v=2", "is_portrait": False, "object_position": "center 40%"},
    {"name": "Great Wall of China", "image_url": "/static/wonders/great_wall.jpg?v=2", "is_portrait": False, "object_position": "center 42%"},
    {"name": "Petra, Jordan", "image_url": "/static/wonders/petra.jpg?v=2", "is_portrait": True, "object_position": "center 30%"},
    {"name": "Colosseum, Italy", "image_url": "/static/wonders/colosseum.jpg?v=2", "is_portrait": False, "object_position": "center 45%"},
    {"name": "Chichén Itzá, Mexico", "image_url": "/static/wonders/chichen_itza.jpg?v=2", "is_portrait": False, "object_position": "center 42%"},
    {"name": "Machu Picchu, Peru", "image_url": "/static/wonders/machu_picchu.jpg?v=2", "is_portrait": False, "object_position": "center 42%"},
    {"name": "Christ the Redeemer, Brazil", "image_url": "/static/wonders/christ_redeemer.jpg?v=2", "is_portrait": True, "object_position": "center 20%"},
]

TRAVEL_QUOTES = [
    {"text": "Travel is the only thing you buy that makes you richer.", "author": "Unknown"},
    {"text": "The world is a book and those who do not travel read only one page.", "author": "Saint Augustine"},
    {"text": "Not all those who wander are lost.", "author": "J.R.R. Tolkien"},
    {"text": "Collect moments, not things—and split the bill fairly.", "author": "TravelExpense"},
    {"text": "Jobs fill your pockets, but adventures fill your soul.", "author": "Jaime Lyn Beatty"},
    {"text": "To travel is to live.", "author": "Hans Christian Andersen"},
    {"text": "Life is either a daring adventure or nothing at all.", "author": "Helen Keller"},
    {"text": "Take only memories, leave only footprints.", "author": "Chief Seattle"},
    {"text": "Once a year, go someplace you have never been before.", "author": "Dalai Lama"},
    {"text": "Adventure is worthwhile in itself.", "author": "Amelia Earhart"},
    {"text": "The journey of a thousand miles begins with a single step.", "author": "Lao Tzu"},
    {"text": "We travel not to escape life, but for life not to escape us.", "author": "Unknown"},
    {"text": "A good traveler has no fixed plans and is not intent on arriving.", "author": "Lao Tzu"},
    {"text": "Oh, the places you'll go!", "author": "Dr. Seuss"},
    {"text": "Travel makes one modest. You see what a tiny place you occupy in the world.", "author": "Gustave Flaubert"},
    {"text": "Better to see something once than to hear about it a thousand times.", "author": "Asian Proverb"},
    {"text": "Live with no excuses and travel with no regrets.", "author": "Oscar Wilde"},
    {"text": "Happiness is a way of travel, not a destination.", "author": "Roy M. Goodman"},
    {"text": "Man cannot discover new oceans unless he has the courage to lose sight of the shore.", "author": "André Gide"},
    {"text": "Wherever you go, go with all your heart.", "author": "Confucius"},
]


@app.get("/", response_class=HTMLResponse)
def intro_page(request: Request) -> HTMLResponse:
    quote = random.choice(TRAVEL_QUOTES)
    wonder = random.choice(SEVEN_WONDERS)
    return templates.TemplateResponse(
        request=request,
        name="intro.html",
        context={"quote": quote, "wonder": wonder},
    )
