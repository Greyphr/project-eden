"""Anime bridge HTTP service for Eden Desktop.

This module re-exports the FastAPI application from services.anime_bridge.main
so it can be imported as `eden.anime_bridge` in the desktop build.
"""
from services.anime_bridge.main import app

__all__ = ["app"]