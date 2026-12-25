#!/usr/bin/env python3
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import config
from services.youtube import get_authenticated_channel_info
from utils import google_api_utils

logger = logging.getLogger(__name__)


def run_auth():
    logger.info("Initializing YouTube Data API v3 OAuth authentication...")
    logger.info("In the browser window, select the Open Neuromorphic YouTube channel / Brand Account.")
    try:
        creds = google_api_utils.get_credentials(
            config.YOUTUBE_TOKEN_FILE, config.YOUTUBE_SCOPES, allow_interactive=True
        )
        if not creds or not creds.valid:
            logger.error("❌ Authentication failed or was aborted.")
            return

        logger.info(f"✅ Token saved to '{config.YOUTUBE_TOKEN_FILE}'")
        try:
            ch = get_authenticated_channel_info()
            handle = f" ({ch['custom_url']})" if ch.get("custom_url") else ""
            logger.info(f"📺 Authenticated YouTube Channel: {ch['title']}{handle} [ID: {ch['id']}]")
        except Exception as ch_err:
            logger.warning(f"Token saved, but could not verify channel info: {ch_err}")
    except Exception as e:
        logger.exception(f"An unexpected error occurred during YouTube auth: {e}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    run_auth()
