import argparse
import os

import uvicorn

from app.main import app


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8420


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Start the PurpleProse backend")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    return parser


def main() -> None:
    args = _build_parser().parse_args()

    host = args.host or os.getenv("PP_BACKEND_HOST") or DEFAULT_HOST
    port = int(args.port or os.getenv("PP_BACKEND_PORT") or DEFAULT_PORT)

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
