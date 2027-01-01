"""How the vector stores are built: the values ingestion and search must agree on.

Ingestion embeds and chunks with them; the search tools embed the query with the
same model. ``read_pages`` rebuilds a page from each chunk's stored offsets, and drops
``CHUNK_OVERLAP`` only for chunks stored before the offsets were (#8).
Changing one means rebuilding every store.

No imports, on purpose: the backend and the ingestors both load this module, and
neither may pull in the other's dependencies.
"""

EMBEDDING_MODEL = "paraphrase-multilingual-MiniLM-L12-v2"
# Commit of huggingface.co/sentence-transformers/<EMBEDDING_MODEL> its files come from.
EMBEDDING_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"

# Sliding window, in characters.
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
