"""Species enrichment: a description and a picture of each species, from Wikipedia.

Each analyzer looks up its own species (``species.analyzer``) and keeps the
pictures in its own workspace, where the Station API reads them
(``GET /species/{id}/image``).  ``wiki_enricher`` does one lookup,
``enrichment_task`` runs the lookups beside the analysis loop.

Needs ``httpx``, which ``silvasonic-core`` installs only with its extra
``enrichment``: the analyzers that run the lookups ask for it, and the other
services' images stay without an HTTP client.
"""
