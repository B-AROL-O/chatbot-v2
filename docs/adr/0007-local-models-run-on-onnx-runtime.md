# 0007. Run the local models on ONNX Runtime instead of PyTorch

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

Two models run on our own machines: the embedding model
(`paraphrase-multilingual-MiniLM-L12-v2`) and the optional reranker
(`RERANKER_MODEL`). Both ran on PyTorch, through `sentence-transformers`. PyTorch
takes up a large part of the Docker image, and issue #79 splits the image in three to
make each one small. The embedding model was also loaded in six places, so a backend that
served all three domains held three copies of it.

`chromadb` already requires ONNX Runtime and `tokenizers`, so both were installed
next to PyTorch.

Existing stores must stay valid: reindexing a full documents store takes hours.
So the vectors had to stay the same.

## Considered options

- **Keep PyTorch.** No work, and `RERANKER_MODEL` keeps accepting any
  `sentence-transformers` reranker. With separate images, both the backend and the
  ingestor would carry PyTorch: a host that runs everything would need 6.4 GB on
  disk instead of 3.94 GB today.
- **ONNX Runtime for the embeddings, and an optional PyTorch image for the
  reranker.** One more image to build, release and document, for a feature that is
  off by default.
- **ONNX Runtime for both** (chosen).

Measured on 4 cores, against `sentence-transformers` on PyTorch 2.16:

| | PyTorch | ONNX Runtime |
| --- | --- | --- |
| Embedding vectors, 219 texts | reference | largest difference 7e-07, same top 10 for all |
| `bge-reranker-v2-m3`, 40 candidates | 39 to 44 s | 39 to 46 s, same order |
| Reranker memory (resident) | 2.3 GB | 1.6 GB |
| of which the system can't reclaim | 0.9 GB | 1.5 GB |

## Decision

- `local_models.py` holds both models. A process has one embedding model, shared by
  the three search tools, or by the ingestors. This replaces `sentence-transformers`
  as ADR-0004's default embedding provider. The model and its vectors stay the same.
- The embedding model comes from the ONNX file its authors publish, at a pinned
  commit and checked by SHA-256. `sme-fetch-model` downloads it. The Docker build
  runs that command; without Docker, a developer runs it once. Nothing downloads
  the model on first use.
- `sme-fetch-model` stores the weights in a file of their own. ONNX Runtime maps such
  a file instead of copying it, which saves about 350 MB per process.
- A test compares the vectors with reference vectors computed on PyTorch
  (`tests/fixtures/embedding/`). The limit is a difference of 1e-5. CI runs it in the
  image.
- `RERANKER_MODEL` needs a model in ONNX format, at full precision unless the operator
  chooses otherwise.

## Consequences

- No store needs reindexing, and `torch`, `transformers` and
  `sentence-transformers` leave the lockfile with 10 other packages.
- `RERANKER_MODEL=BAAI/bge-reranker-v2-m3`, the example in 2.6.0, no longer loads:
  that repository has no ONNX file. Search goes on without reranking and logs a
  warning. `onnx-community/bge-reranker-v2-m3-ONNX` holds the same weights.
- A reranker without a published ONNX file has to be converted first, outside this
  project.
- We now own what `sentence-transformers` did for us: tokenizing, padding, pooling and
  the 128-token limit. The reference vectors guard it.
- A new clone needs one more command before the first search or ingestion.
- Not measured: `linux/arm64`, where CI builds the image but does not run it.
- Revisit if we want a model with no ONNX version, or if the models move to a GPU or
  a separate service.
