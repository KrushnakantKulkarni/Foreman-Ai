from urllib.parse import urlsplit

from starlette.middleware.cors import CORSMiddleware


def configure_cors(app, origins: list[str]):
    for origin in origins:
        parsed = urlsplit(origin)

        if (
            "*" in origin
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Invalid CORS origin configuration")

    return CORSMiddleware(
        app,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=[
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        ],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-CSRF-Token",
            "Idempotency-Key",
        ],
        expose_headers=[
            "X-Request-ID",
            "Retry-After",
        ],
        max_age=600,
    )
