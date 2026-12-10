"""CLI tool to generate and export openapi.json from Integrity Oracle FastAPI app."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

from integrity_oracle.app import create_app
from integrity_oracle.config import Config
from integrity_oracle.state import AppState


def generate_openapi_json(output_path: Path) -> None:
    """Generate OpenAPI schema and save to output_path."""
    mock_pool = MagicMock()
    config = Config.from_env()
    state = AppState(
        pool=mock_pool,
        config=config,
    )
    app = create_app(state)
    openapi_schema = app.openapi()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(openapi_schema, f, indent=2)

    print(f"OpenAPI schema successfully written to {output_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate openapi.json for Integrity Oracle")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("openapi.json"),
        help="Output path for openapi.json (default: openapi.json)",
    )
    args = parser.parse_args()
    generate_openapi_json(args.output)


if __name__ == "__main__":
    main()
