import base64
import binascii
import hmac
import os
import re
import secrets
import smtplib
import ssl
import time
from collections import defaultdict, deque
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import auth
import database
from game_logic import accuse, check_challenge_answer, get_challenge, start_game
from vocabulary import (
    get_vocabulary_exercises,
    get_vocabulary_games,
    get_vocabulary_missions,
)


app = FastAPI(title="The Last Chime")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
if not STATIC_DIR.is_dir():
    STATIC_DIR = BASE_DIR / "data" / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
SESSION_COOKIE = "last_chime_session"
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_ATTEMPTS = 5
REGISTRATION_MAX_ATTEMPTS = 5
login_attempts = defaultdict(deque)
password_reset_attempts = defaultdict(deque)


class RegisterPayload(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=128)
    english_level: Literal["A1", "A2", "B1", "B2", "C1", "C2"] = "B2"


class LoginPayload(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class PasswordResetRequestPayload(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class PasswordResetPayload(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=6, max_length=6)
    password: str = Field(min_length=10, max_length=128)
    password_confirmation: str = Field(min_length=10, max_length=128)


class AnswerPayload(BaseModel):
    answer: str = Field(min_length=1, max_length=100)


class ProfilePayload(BaseModel):
    display_name: str = Field(min_length=1, max_length=32)
    date_of_birth: str | None = None
    phone: str | None = Field(default=None, max_length=32)
    avatar_data: str | None = Field(default=None, max_length=2_800_000)
    remove_avatar: bool = False


def get_current_session(request: Request) -> dict:
    session = auth.get_session(request.cookies.get(SESSION_COOKIE))
    if not session:
        raise HTTPException(
            status_code=401,
            detail={"code": "authentication_required", "message": "Please sign in."},
        )
    if auth.is_user_banned(session["user"]["id"]):
        auth.delete_session(session["session_hash"])
        raise HTTPException(
            status_code=403,
            detail={"code": "user_banned", "message": "This account is banned."},
        )
    return session


def require_csrf(request: Request, session: dict) -> None:
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not hmac.compare_digest(supplied_token, session["csrf_token"]):
        raise HTTPException(
            status_code=403,
            detail={"code": "csrf_failed", "message": "Request verification failed."},
        )


def secure_cookie_enabled(request: Request) -> bool:
    configured_value = os.environ.get("GAME_COOKIE_SECURE")
    if configured_value is not None:
        return configured_value.casefold() in {"1", "true", "yes"}
    return request.url.scheme.casefold() == "https"


def set_session_cookie(
    response: Response, cookie_value: str, request: Request
) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=cookie_value,
        max_age=auth.SESSION_LIFETIME,
        httponly=True,
        secure=secure_cookie_enabled(request),
        samesite="lax",
        path="/",
    )


def enforce_login_limit(request: Request) -> deque:
    now = time.monotonic()
    client_ip = request.client.host if request.client else "unknown"
    attempts = login_attempts[client_ip]
    while attempts and now - attempts[0] >= LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    if len(attempts) >= LOGIN_MAX_ATTEMPTS:
        retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - attempts[0])))
        raise HTTPException(
            status_code=429,
            detail={
                "code": "login_rate_limited",
                "message": "Too many login attempts. Try again later.",
            },
            headers={"Retry-After": str(retry_after)},
        )
    return attempts


def enforce_registration_limit(request: Request) -> None:
    client_ip = request.client.host if request.client else "unknown"
    attempts = login_attempts[f"registration:{client_ip}"]
    now = time.monotonic()
    while attempts and now - attempts[0] >= LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    if len(attempts) >= REGISTRATION_MAX_ATTEMPTS:
        retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - attempts[0])))
        raise HTTPException(
            status_code=429,
            detail={
                "code": "registration_rate_limited",
                "message": "Too many registration attempts. Try again later.",
            },
            headers={"Retry-After": str(retry_after)},
        )
    attempts.append(now)


def password_reset_mail_settings() -> dict:
    required = {
        "host": os.environ.get("GAME_SMTP_HOST", "").strip(),
        "username": os.environ.get("GAME_SMTP_USERNAME", "").strip(),
        "password": os.environ.get("GAME_SMTP_PASSWORD", ""),
        "sender": os.environ.get("GAME_SMTP_FROM", "").strip(),
    }
    if not all(required.values()):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "email_delivery_not_configured",
                "message": "Password reset email is not configured on the server.",
            },
        )
    try:
        port = int(os.environ.get("GAME_SMTP_PORT", "587"))
    except ValueError as error:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "email_delivery_not_configured",
                "message": "Password reset email settings are invalid.",
            },
        ) from error
    if not 1 <= port <= 65535:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "email_delivery_not_configured",
                "message": "Password reset email settings are invalid.",
            },
        )
    return {
        **required,
        "port": port,
        "use_ssl": os.environ.get("GAME_SMTP_USE_SSL", "").casefold()
        in {"1", "true", "yes"} or port == 465,
    }


def send_password_reset_email(email: str, code: str, settings: dict) -> None:
    message = EmailMessage()
    message["Subject"] = "Password reset code"
    message["From"] = settings["sender"]
    message["To"] = email
    message.set_content(
        "Use this code to reset your account password: "
        f"{code}\n\nThe code expires in 10 minutes. "
        "If you did not request a password reset, ignore this email."
    )
    context = ssl.create_default_context()
    if settings["use_ssl"]:
        with smtplib.SMTP_SSL(
            settings["host"], settings["port"], timeout=15, context=context
        ) as server:
            server.login(settings["username"], settings["password"])
            server.send_message(message)
        return
    with smtplib.SMTP(settings["host"], settings["port"], timeout=15) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
        server.login(settings["username"], settings["password"])
        server.send_message(message)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(BASE_DIR / "game.html")


@app.get("/game", include_in_schema=False)
@app.get("/menu", include_in_schema=False)
@app.get("/login", include_in_schema=False)
@app.get("/play", include_in_schema=False)
def game_page():
    return FileResponse(BASE_DIR / "game.html")


@app.get("/game.js", include_in_schema=False)
def game_script():
    return FileResponse(BASE_DIR / "game.js", media_type="text/javascript")


@app.get("/api/auth/email-availability")
def check_email_availability(email: str, request: Request):
    ip = request.client.host if request.client else "unknown"
    attempts = login_attempts[f"email:{ip}"]
    now = time.monotonic()
    while attempts and now - attempts[0] >= 60:
        attempts.popleft()
    if len(attempts) >= 30:
        raise HTTPException(status_code=429, detail="Please wait before checking again.")
    attempts.append(now)

    normalized_email = auth.normalize_email(email)
    if not auth.valid_email(normalized_email):
        return {"valid": False, "available": False, "code": "invalid_email"}
    return {"valid": True}


@app.post("/api/auth/register")
def register(
    payload: RegisterPayload,
    response: Response,
    request: Request,
):
    enforce_registration_limit(request)
    try:
        username, email, english_level = auth.validate_registration(
            payload.username,
            payload.email,
            payload.password,
            payload.english_level,
        )
    except ValueError as error:
        code = str(error)
        messages = {
            "username": "Use 3–32 English letters, numbers, dots, underscores, or dashes.",
            "email": "Enter a valid email address.",
            "password": (
                "Use 10-128 characters with a lowercase letter, an uppercase "
                "letter, a number, and a symbol."
            ),
            "english_level": "Choose a valid English level.",
        }
        raise HTTPException(
            status_code=422, detail={"code": code, "message": messages[code]}
        ) from error

    try:
        user = auth.create_user(
            username, email, payload.password, english_level
        )
    except database.INTEGRITY_ERRORS as error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "account_unavailable",
                "message": "The account could not be created with those details.",
            },
        ) from error

    cookie_value, csrf_token = auth.create_session(user["id"])
    set_session_cookie(response, cookie_value, request)
    return {"authenticated": True, "user": user, "csrf_token": csrf_token}


@app.post("/api/auth/login")
def login(payload: LoginPayload, request: Request, response: Response):
    attempts = enforce_login_limit(request)
    user = auth.authenticate_user(payload.email, payload.password)
    if not user:
        attempts.append(time.monotonic())
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_credentials",
                "message": "Email or password is incorrect.",
            },
        )
    if auth.is_user_banned(user["id"]):
        attempts.clear()
        raise HTTPException(
            status_code=403,
            detail={"code": "user_banned", "message": "This account is banned."},
        )
    attempts.clear()
    cookie_value, csrf_token = auth.create_session(user["id"])
    set_session_cookie(response, cookie_value, request)
    return {"authenticated": True, "user": user, "csrf_token": csrf_token}


@app.post("/api/auth/password-reset/request")
def request_password_reset(
    payload: PasswordResetRequestPayload,
    request: Request,
):
    settings = password_reset_mail_settings()
    client_ip = request.client.host if request.client else "unknown"
    attempts = password_reset_attempts[client_ip]
    now = time.monotonic()
    while attempts and now - attempts[0] >= 60 * 60:
        attempts.popleft()
    if len(attempts) >= 5:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "password_reset_rate_limited",
                "message": "Too many password reset requests. Try again later.",
            },
            headers={"Retry-After": str(max(1, int(60 * 60 - (now - attempts[0]))))},
        )
    attempts.append(now)

    code = f"{secrets.randbelow(1_000_000):06d}"
    reset = auth.create_password_reset(payload.email, code)
    if reset and reset[1]:
        try:
            send_password_reset_email(reset[0], code, settings)
        except (OSError, smtplib.SMTPException) as error:
            auth.invalidate_password_reset(reset[0])
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "password_reset_email_failed",
                    "message": "Could not send the reset email. Try again later.",
                },
            ) from error
    return {
        "message": "If an account exists for this email, a reset code will be sent."
    }


@app.post("/api/auth/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetPayload):
    if not re.fullmatch(r"\d{6}", payload.code):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_reset_code",
                "message": "Enter the six-digit reset code.",
            },
        )
    if payload.password != payload.password_confirmation:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "password_confirmation_mismatch",
                "message": "The passwords do not match.",
            },
        )
    try:
        changed = auth.reset_password(payload.email, payload.code, payload.password)
    except ValueError as error:
        if str(error) != "password":
            raise
        raise HTTPException(
            status_code=422,
            detail={
                "code": "weak_password",
                "message": (
                    "Use 10-128 characters with a lowercase letter, an uppercase "
                    "letter, a number, and a symbol."
                ),
            },
        ) from error
    if not changed:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_or_expired_reset_code",
                "message": "The code is incorrect or expired. Request a new code.",
            },
        )
    return {"password_reset": True}


@app.get("/api/auth/me")
def current_user(request: Request):
    session = auth.get_session(request.cookies.get(SESSION_COOKIE))
    if not session:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": session["user"],
        "csrf_token": session["csrf_token"],
    }


@app.post("/api/auth/logout")
def logout(
    request: Request,
    response: Response,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)
    auth.delete_session(session["session_hash"])
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=secure_cookie_enabled(request),
        samesite="lax",
    )
    return {"authenticated": False}


@app.post("/api/auth/profile")
def save_profile(
    payload: ProfilePayload,
    request: Request,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)

    display_name = payload.display_name.strip()
    if not display_name or not display_name.isprintable():
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_profile", "message": "Enter a valid display name."},
        )

    date_of_birth = None
    if payload.date_of_birth:
        try:
            parsed_date = date.fromisoformat(payload.date_of_birth)
        except ValueError as error:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_profile",
                    "message": "Enter a valid date of birth.",
                },
            ) from error
        if parsed_date > date.today():
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_profile",
                    "message": "Date of birth cannot be in the future.",
                },
            )
        date_of_birth = parsed_date.isoformat()

    phone = (payload.phone or "").strip() or None
    if phone and not re.fullmatch(r"\+?[0-9\s().-]{7,32}", phone):
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_profile", "message": "Enter a valid phone number."},
        )

    avatar_data = None
    avatar_mime_type = None
    if payload.avatar_data is not None:
        header, separator, encoded_image = payload.avatar_data.partition(",")
        allowed_types = {
            "data:image/png;base64": (b"\x89PNG\r\n\x1a\n",),
            "data:image/jpeg;base64": (b"\xff\xd8\xff",),
            "data:image/gif;base64": (b"GIF87a", b"GIF89a"),
            "data:image/webp;base64": (b"RIFF",),
        }
        signatures = allowed_types.get(header)
        if not separator or not signatures:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_avatar", "message": "Unsupported image format."},
            )
        try:
            image_bytes = base64.b64decode(encoded_image, validate=True)
        except (binascii.Error, ValueError) as error:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_avatar", "message": "Invalid image data."},
            ) from error
        is_valid_signature = any(
            image_bytes.startswith(signature) for signature in signatures
        )
        if (
            not is_valid_signature
            or len(image_bytes) > 2 * 1024 * 1024
            or (
                header == "data:image/webp;base64"
                and image_bytes[8:12] != b"WEBP"
            )
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_avatar",
                    "message": "Choose a valid image no larger than 2 MB.",
                },
            )
        avatar_data = encoded_image
        avatar_mime_type = header[5:-7]

    try:
        return auth.update_profile(
            session["user"]["id"],
            display_name,
            date_of_birth,
            phone,
            avatar_data,
            avatar_mime_type,
            payload.remove_avatar,
        )
    except LookupError as error:
        raise HTTPException(
            status_code=404, detail="The account no longer exists."
        ) from error


@app.get("/api/game")
def get_game(session: dict = Depends(get_current_session)):
    game = start_game()
    game["progress"] = auth.get_progress(session["user"]["id"])
    return game


@app.get("/api/game/vocabulary")
def get_vocabulary(session: dict = Depends(get_current_session)):
    return {
        "exercises": get_vocabulary_exercises(),
        "games": get_vocabulary_games(),
        "missions": get_vocabulary_missions(
            session["user"]["english_level"]
        ),
    }


@app.post("/api/game/restart")
def restart_game(
    request: Request,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)
    return auth.reset_progress(session["user"]["id"])


@app.post("/api/game/clues/{clue_id}")
def record_clue(
    clue_id: int,
    request: Request,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)
    game = start_game()
    if clue_id < 0 or clue_id >= len(game["clues"]):
        raise HTTPException(status_code=404, detail="Clue not found.")
    return auth.save_clue(session["user"]["id"], clue_id)


@app.get("/api/game/challenge")
def current_challenge(session: dict = Depends(get_current_session)):
    progress = auth.get_progress(session["user"]["id"])
    challenge = get_challenge(progress["stage"])
    return challenge or {"stage": progress["stage"], "complete": True}


@app.post("/api/game/answer")
def submit_answer(
    payload: AnswerPayload,
    request: Request,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)
    user_id = session["user"]["id"]
    progress = auth.get_progress(user_id)

    challenge = get_challenge(progress["stage"])
    if not challenge:
        return {"correct": True, "progress": progress, "complete": True}

    correct = check_challenge_answer(progress["stage"], payload.answer)
    if correct:
        progress = auth.advance_stage(user_id, progress["stage"])
    return {"correct": correct, "progress": progress}


@app.post("/api/accuse/{suspect_id}")
def accuse_player(
    suspect_id: str,
    request: Request,
    session: dict = Depends(get_current_session),
):
    require_csrf(request, session)
    user_id = session["user"]["id"]
    progress = auth.get_progress(user_id)
    if progress["stage"] < 2:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "challenges_required",
                "message": "Complete the case challenges first.",
            },
        )
    verdict = accuse(suspect_id)
    if verdict["correct"]:
        verdict["progress"] = auth.complete_game(user_id)
    return verdict
