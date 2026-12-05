"""Entry point: ``python -m silvasonic.api`` serves the Station API with Uvicorn."""

import uvicorn
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings


def main() -> None:
    """Serve the API on ``SILVASONIC_API_PORT`` until SIGTERM."""
    settings = ApiSettings()
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",  # inside the container; compose binds the host side
        port=settings.API_PORT,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
