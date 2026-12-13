"""Wikidata: client.py fetches entities, extract.py decodes values,
language.py applies tag/fallback policy, plans.py maps them onto record
models (QIDs and PIDs are Wikidata's own, so plans stay data).
"""

from pkit.meta.wikidata.client import API_URL, WikidataClient, parse_qid

__all__ = ["API_URL", "WikidataClient", "parse_qid"]
