from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.users import router as users_router
from app.api.conversation import router as conversation_router
from app.api.chat import router as chat_router
from app.api.payments import router as payments_router
from app.api.webhooks import router as webhooks_router
from app.core.config import settings
from app.core.exceptions import register_exception_handlers


app = FastAPI(
    title="Project Titan API",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Has-More", "X-Next-Cursor", "Server-Timing"],
)


register_exception_handlers(app)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(conversation_router)
app.include_router(chat_router)
app.include_router(payments_router)
app.include_router(webhooks_router)

from app.api.admin import router as admin_router
app.include_router(admin_router)


@app.get("/")
def root():
    return {
        "message": "Welcome to Project Titan..  🚀"
    }

@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "version": app.version,
    }