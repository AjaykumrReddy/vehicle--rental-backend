from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from .routers import users, vehicles, bookings, owner
from .routers import owner_additional, messaging, websocket, error_audit, reviews, notifications, licence, vehicle_verification, payouts, support, account, legal
from .payment import router as payment_router
from .logging_config import setup_logging
from .middleware import LoggingMiddleware
from .error_middleware import ErrorAuditMiddleware
from .db import engine
from .lifecycle import apply_schema_upgrades
from .housekeeping import housekeeping_loop, run_housekeeping, cron_secret_ok
import asyncio
from contextlib import asynccontextmanager
from fastapi import Header, HTTPException

# Initialize logging
setup_logging()
apply_schema_upgrades(engine)

@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(housekeeping_loop())
    yield
    task.cancel()


app = FastAPI(
    lifespan=lifespan,
    title="Vaahi API",
    description="Vehicle rental platform API",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add logging middleware
app.add_middleware(LoggingMiddleware)
# Add error audit middleware
app.add_middleware(ErrorAuditMiddleware)

# Include routers
app.include_router(users.router)
app.include_router(vehicles.router)
app.include_router(bookings.router)
app.include_router(owner.router)
app.include_router(reviews.router)
app.include_router(notifications.router)
app.include_router(licence.router)
app.include_router(vehicle_verification.router)
app.include_router(payouts.router)
app.include_router(support.router)
app.include_router(account.router)
app.include_router(legal.router)
app.include_router(owner_additional.router)
app.include_router(messaging.router)
app.include_router(websocket.router)
app.include_router(payment_router.router)
app.include_router(error_audit.router)

@app.get("/")
def root():
    return {"message": "Vaahi API", "version": "1.0.1"}

@app.post("/internal/housekeeping")
def housekeeping_endpoint(x_cron_secret: str = Header(default="")):
    """For an external cron (it also keeps the free-tier server awake). Needs CRON_SECRET to be set."""
    if not cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=403, detail="Forbidden")
    return run_housekeeping()


@app.get("/health")
def health_check():
    return {"status": "healthy"}

