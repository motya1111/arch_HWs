from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import Response
from prometheus_client import CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
from app.metrics import Lag

REGISTRY = CollectorRegistry()


@asynccontextmanager
async def lifespan(app):
    lag = Lag(REGISTRY)
    yield
    lag.close()


app = FastAPI(title="Independent Consumer Lag Exporter", lifespan=lifespan)


@app.get("/metrics")
def metrics():
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health():
    return {"status": "ok"}
