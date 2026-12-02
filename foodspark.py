"""Compatibility import for callers migrated to the direct X-Byte DL295 feed.

No FoodSpark host or browser fallback is contacted. New code should import
``search_live`` from :mod:`xbyte_grocery`.
"""
from xbyte_grocery import search_live

__all__ = ["search_live"]
