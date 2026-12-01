"""Managed-deployment worker entrypoint.

The platform injects MISTRAL_SA_TOKEN_PATH and DEPLOYMENT_NAME; the SDK
reads them from the environment. No API key in the image or repo.
"""
import asyncio

from mistralai import workflows

from worker.workflows.render_album_video import RenderAlbumVideo


async def main() -> None:
    await workflows.run_worker([RenderAlbumVideo])


if __name__ == "__main__":
    asyncio.run(main())
