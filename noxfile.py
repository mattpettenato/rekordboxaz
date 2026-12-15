from __future__ import annotations

import nox

nox.options.sessions = ["lint", "tests", "security"]
nox.options.default_venv_backend = "virtualenv"


@nox.session(python="3.13")
def lint(session: nox.Session) -> None:
    session.install("-e", ".[dev,mcp]")
    session.run("ruff", "format", "--check", ".")
    session.run("ruff", "check", ".")
    session.run("mypy", "src")
    session.run("python", "scripts/ci_guard.py")
    session.run("python", "-m", "compileall", "-q", "src")


@nox.session(python=["3.10", "3.13"])
def tests(session: nox.Session) -> None:
    session.install("-e", ".[mcp]", "pytest>=7", "pytest-cov>=5")
    session.run("pytest")


@nox.session(python="3.13")
def security(session: nox.Session) -> None:
    session.install("pip>=26.2")
    session.install("--only-deps", ".[dev,mcp]")
    session.run("pip-audit", "--strict")
