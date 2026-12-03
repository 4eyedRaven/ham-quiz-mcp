"""ham-quiz-mcp: daily spaced-repetition quizzes for the US amateur radio license exams, over Streamable HTTP at /mcp."""
from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import study
from .auth import SCOPE, OwnerAuthProvider
from .pools import load_pool

log = logging.getLogger("hamquiz")
Pool = Literal["technician", "general"]
STARTED = time.time()


@dataclass
class Config:
    public_base_url: str
    oauth_passphrase: str
    allowed_hosts: list[str]
    allowed_origins: list[str] = field(default_factory=lambda: ["https://claude.ai", "https://claude.com"])
    tz: str = "America/New_York"
    data_dir: Path = Path("/data")
    host: str = "0.0.0.0"
    port: int = 8830

    @classmethod
    def from_env(cls) -> "Config":
        def csv(name: str) -> list[str]:
            return [s.strip() for s in os.environ.get(name, "").split(",") if s.strip()]

        port = int(os.environ.get("PORT", "8830"))
        base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        hosts = csv("ALLOWED_HOSTS") or ([urlparse(base).netloc] if base else [])
        cfg = cls(
            public_base_url=base,
            oauth_passphrase=os.environ.get("OAUTH_PASSPHRASE", ""),
            allowed_hosts=hosts + [f"localhost:{port}", f"127.0.0.1:{port}"],
            allowed_origins=csv("ALLOWED_ORIGINS") or ["https://claude.ai", "https://claude.com"],
            tz=os.environ.get("HAMQUIZ_TZ", "America/New_York"),
            data_dir=Path(os.environ.get("HAMQUIZ_DATA_DIR", "/data")),
            host=os.environ.get("HOST", "0.0.0.0"),
            port=port,
        )
        cfg.check()
        return cfg

    def check(self) -> None:
        problems = []
        if not self.public_base_url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            problems.append("PUBLIC_BASE_URL must be the https origin the tunnel serves (e.g. https://ham.example.com)")
        if len(self.oauth_passphrase) < 12:
            problems.append("OAUTH_PASSPHRASE must be at least 12 characters")
        ZoneInfo(self.tz)  # raises on an unknown zone
        if problems:
            raise SystemExit("ham-quiz-mcp config: " + "; ".join(problems))


INSTRUCTIONS = """Daily study for the US amateur radio license exams (Technician by default, or General).
Typical day: call daily_quiz, ask its questions one at a time without showing the answer, and after each reply call
answer_question with the letter (and guessed=true if the user says they guessed). Show figures with get_figure.
For a practice exam: start_mock_exam, give all 35 questions, then grade_mock_exam. progress shows due reviews,
accuracy, streak, expected score and pass chance."""


def build_server(cfg: Config, clock: Callable[[], datetime] | None = None) -> tuple[MCPServer, OwnerAuthProvider]:
    tz = ZoneInfo(cfg.tz)
    now = clock or (lambda: datetime.now(timezone.utc))
    db = study.connect(cfg.data_dir / "hamquiz.db")
    provider = OwnerAuthProvider(cfg.data_dir, cfg.public_base_url, cfg.oauth_passphrase, db)
    auth = AuthSettings(
        issuer_url=cfg.public_base_url,
        resource_server_url=provider.resource_url,
        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
        validate_token_resource=True,
    )
    mcp = MCPServer("ham-quiz", instructions=INSTRUCTIONS, auth_server_provider=provider, auth=auth)

    @mcp.tool()
    def daily_quiz(pool: Pool = "technician", count: int = 10) -> dict:
        """Today's quiz: reviews that are due come first, then new questions spread across the exam's 35 groups.
        Answers are not included; check each reply with answer_question."""
        return study.daily_quiz(db, pool, now(), tz, count)

    @mcp.tool()
    def answer_question(question_id: str, answer: str, guessed: bool = False, pool: Pool = "technician") -> dict:
        """Record the user's answer (A-D) to one question. Set guessed=true if they said they guessed.
        Returns right/wrong, the correct answer and when the question comes back. Misses and guesses return tomorrow."""
        return study.answer_question(db, pool, question_id, answer, guessed, now(), tz)

    @mcp.tool()
    def start_mock_exam(pool: Pool = "technician") -> dict:
        """Start a practice exam: 35 questions, one from each group, like the real exam. Answers are not included."""
        return study.start_mock_exam(db, pool, now(), tz)

    @mcp.tool()
    def grade_mock_exam(exam_id: str, answers: str, pool: Pool = "technician") -> dict:
        """Grade a practice exam. answers: 35 letters in question order ('-' for blank), or pairs like '1=B, 2=D'.
        Passing is 26 of 35. Lists every miss with the correct answer; misses are due in tomorrow's quiz."""
        return study.grade_mock_exam(db, pool, exam_id, answers, now(), tz)

    @mcp.tool()
    def progress(pool: Pool = "technician") -> dict:
        """Study progress: questions seen, due today, accuracy, streak, expected exam score, pass chance and the
        weakest groups."""
        return study.progress(db, pool, now(), tz)

    @mcp.tool()
    def get_figure(name: str, pool: Pool = "technician") -> Image:
        """Show an exam figure, by name (e.g. 'T-1', 't-2.png', 'G7-1') or by a question id that uses it."""
        p = load_pool(pool, study.local_day(now(), tz))
        try:
            return Image(path=p.figure_path(name))
        except ValueError as e:
            raise study.StudyError(str(e)) from e

    @mcp.tool()
    def list_pools(pool: Pool = "technician") -> dict:
        """The question pools included, their valid dates and which is in force today. (pool is accepted for
        consistency; every pool is listed.)"""
        return study.list_pools(now(), tz)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "uptime_s": round(time.time() - STARTED)})

    mcp.custom_route("/oauth/login", methods=["GET"])(provider.login_get)
    mcp.custom_route("/oauth/login", methods=["POST"], name="oauth_login_post")(provider.login_post)
    return mcp, provider


class SecurityHeaders:
    """Adds anti-framing headers and logs one line per request (method, path, status, time; never tokens or bodies)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        t0, status = time.time(), {}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                message.setdefault("headers", [])
                message["headers"] += [(b"x-frame-options", b"DENY"), (b"content-security-policy", b"frame-ancestors 'none'"),
                                       (b"referrer-policy", b"no-referrer")]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if scope["path"] != "/healthz":
                hdrs = dict(scope.get("headers") or [])
                log.info("%s %s -> %s %dms auth=%s", scope["method"], scope["path"], status.get("code", "-"),
                         (time.time() - t0) * 1000, "bearer" if b"authorization" in hdrs else "none")


def build_app(cfg: Config, clock: Callable[[], datetime] | None = None):
    mcp, _provider = build_server(cfg, clock)
    app = mcp.streamable_http_app(
        stateless_http=True,  # a restart never strands a session
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=cfg.allowed_hosts, allowed_origins=cfg.allowed_origins),
        host=cfg.host,
    )
    return SecurityHeaders(app)


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    import uvicorn

    cfg = Config.from_env()
    # The port is published on the host's loopback only, so every request comes through cloudflared (or a local
    # check); trust its X-Forwarded-For for the real client address used by the sign-in throttle.
    uvicorn.run(build_app(cfg), host=cfg.host, port=cfg.port, proxy_headers=True, forwarded_allow_ips="*",
                log_level="warning")


if __name__ == "__main__":
    main()
