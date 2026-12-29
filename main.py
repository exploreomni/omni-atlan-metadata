"""Run the Omni app locally: HTTP handler and worker in one process.

    uv run python main.py

``run_dev_combined`` brings up an in-process workflow runtime and in-process
state, secret and object stores, so no Temporal CLI or Dapr sidecar is needed.
The server listens on http://localhost:8000. In a container the base image's
CLI starts the app from ``ATLAN_APP_MODULE`` instead (see the Dockerfile).
"""

import asyncio

from application_sdk.main import run_dev_combined

from app.omni_app import OmniApp  # importing it also registers OmniHandler

if __name__ == "__main__":
    asyncio.run(run_dev_combined(OmniApp))
