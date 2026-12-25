from fastapi import FastAPI

from app.api import auth, health, images, transforms


def create_app() -> FastAPI:
    app = FastAPI(title="Image Processor", version="0.1.0")
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(images.router)
    app.include_router(transforms.router)
    return app


app = create_app()
