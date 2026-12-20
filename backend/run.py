"""Run the application using the selected environment mode."""

import uvicorn

from app.config import get_settings


def main() -> None:
    settings = get_settings()
    settings.validate_runtime()
    uvicorn.run(
        "app.api.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.app_env == "development",
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
