"""FastAPI application. M0 placeholder: only a liveness probe. Routes arrive in M1/M2."""

from fastapi import FastAPI

app = FastAPI(title="Hybrid PDF Editor API", version="0.1.0")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
