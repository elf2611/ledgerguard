from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from app.api.errors import register_exception_handlers
from app.api.v1.api_keys import router as api_keys_router
from app.core.config import Settings
from app.infrastructure.db.session import create_engine_and_sessionmaker


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage AsyncEngine lifecycle across FastAPI startup and shutdown."""
    settings = Settings()
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    app.state.settings = settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(title="LedgerGuard", max_body_size=1_048_576, lifespan=lifespan)
register_exception_handlers(app)
app.include_router(api_keys_router)


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "healthy", "application": "LedgerGuard"}


@app.post("/accounts")
def create_account(name: str, email: str) -> dict[str, str]:
    return {"message": "Account created", "name": name, "email": email}


@app.get("/accounts/{account_id}")
def get_account(account_id: int) -> dict[str, int]:
    return {"account_id": account_id}


@app.get("/test-transfer")
def test_transfer(balance: int, amount: int) -> dict[str, object]:

    if amount <= 0:
        raise HTTPException(status_code=400, detail="Transfer amount must be positive")

    if amount > balance:
        raise HTTPException(status_code=400, detail="Insufficient balance")

    return {"message": "Transfer successful", "remaining_balance": balance - amount}
