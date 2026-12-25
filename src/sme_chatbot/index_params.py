"""How the vector stores are built: the values ingestion and search must agree on.

Ingestion embeds and chunks with them; the search tools embed the query with the
same model, and ``read_pages`` rejoins a page's chunks by dropping their overlap.
Changing one means rebuilding every store.

No imports, on purpose: the backend and the ingestors both load this module, and
neither may pull in the other's dependencies.
"""

EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"

# Sliding window, in characters.
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
