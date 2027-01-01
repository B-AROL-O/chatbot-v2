"""Offline retrieval benchmark — WP0 of the retrieval-improvement plan.

    uv run sme-chatbot-eval-retrieval --dataset tests/fixtures/eval/fixture-alpha-domande.csv

Sends each golden question straight to the ``documents`` retriever — no LLM,
no HTTP — and reports whether the gold page comes back, per strategy
(``dense``, ``lexical``, ``hybrid``, plus ``reranked`` when ``RERANKER_MODEL``
is set). One run takes seconds (minutes with a reranker on a CPU), against the
35 minutes of a full ``sme-chatbot-eval`` run, so it is the oracle for any
retrieval change (fusion, chunking, embedding model, reranker).

A hit is a result from the gold document (the ``Document ID`` column when set,
else ``Documento`` compared as ``scoring._document_key``) whose PDF page is within ``--page-tolerance`` of
``Pag. stampata + --page-offset`` — the runner's own page mapping. Items with
no gold page (refusals, scoping) are skipped. Each query runs as production
does after plan WP2a: scoped to the item's matricola, no language filter.

Items without a ``Document ID`` whose ``Documento`` names more than one document
under their matricola are listed on stderr: their hits may come from the wrong one.

This measures *retrieval of the literal question*. The LLM rewrites queries
and can take several rounds, so a miss here is not a guaranteed wrong
answer — but a hit at rank 1 almost always becomes a right one.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sme_chatbot import config
from sme_chatbot.eval.dataset import DatasetError, EvalItem, discover_datasets, load_dataset, parse_only
from sme_chatbot.eval.scoring import _document_key, is_gold_document

logger = logging.getLogger(__name__)

STRATEGIES = ("dense", "lexical", "hybrid")
DEFAULT_KS = (1, 5, 10, 20)


@dataclass
class ItemRank:
    id: str
    question: str
    expected_pdf_pages: list[int]
    ranks: dict[str, int | None] = field(default_factory=dict)  # strategy -> 1-based rank, None = miss


def _hit(item: EvalItem, result: tuple[str, str, dict, float | None], *, offset: int, tolerance: int) -> bool:
    meta = result[2] or {}
    if not is_gold_document(item, meta.get("document_id"), str(meta.get("filename") or "")):
        return False
    page = meta.get("page")
    return isinstance(page, int) and any(abs(page - (p + offset)) <= tolerance for p in item.gold_pages)


def rank_item(item: EvalItem, depth: int, *, offset: int, tolerance: int) -> ItemRank:
    """Rank of the first gold hit under each strategy (``None`` = not in ``depth``)."""
    from sme_chatbot.core.events import RequestIdentity
    from sme_chatbot.tools import docsvc_rag
    from sme_chatbot.tools.access_filter import build_where

    where = build_where(RequestIdentity(), serial=item.serial)
    pool = docsvc_rag._CANDIDATES
    dense = docsvc_rag._dense_hits(item.domanda, where, max(depth, pool))
    lexical = docsvc_rag._lexical_hits(item.domanda, where, max(depth, pool))
    # Fused from as many candidates as production takes, whatever the depth reported.
    fused = docsvc_rag._fuse(dense[:pool], lexical[:pool])
    ranked = {"dense": dense[:depth], "lexical": lexical[:depth], "hybrid": fused[:depth]}
    if docsvc_rag._get_reranker(wait=True) is not None:
        ranked["reranked"] = docsvc_rag._rerank(item.domanda, fused)[:depth]

    out = ItemRank(
        id=item.id,
        question=item.domanda,
        expected_pdf_pages=sorted(p + offset for p in item.gold_pages),
    )
    for strategy, results in ranked.items():
        out.ranks[strategy] = next(
            (i + 1 for i, r in enumerate(results) if _hit(item, r, offset=offset, tolerance=tolerance)), None
        )
    return out


def ambiguous_documents(items: list[EvalItem], collection) -> dict[str, list[str]]:
    """Items whose ``Documento`` names several documents under their matricola: id -> document ids.

    Only items without a ``Document ID``: with one, the name is not used. Reads
    the chunks' metadata once per matricola (``collection`` is the Chroma one).
    """
    from sme_chatbot.core.events import RequestIdentity
    from sme_chatbot.tools.access_filter import build_where

    by_serial: dict[str | None, dict[str, set[str]]] = {}
    found: dict[str, list[str]] = {}
    for item in items:
        if item.gold_document_id or not item.gold_document:
            continue
        if item.serial not in by_serial:
            where = build_where(RequestIdentity(), serial=item.serial)
            got = collection.get(where=where, include=["metadatas"]) if where else collection.get(include=["metadatas"])
            names: dict[str, set[str]] = {}
            for meta in got["metadatas"]:
                meta = meta or {}
                names.setdefault(_document_key(str(meta.get("filename") or "")), set()).add(str(meta.get("document_id") or ""))
            by_serial[item.serial] = names
        ids = by_serial[item.serial].get(_document_key(item.gold_document), set())
        if len(ids) > 1:
            found[item.id] = sorted(ids)
    return found


def recall_at(ranks: list[ItemRank], strategy: str, k: int) -> float:
    if not ranks:
        return 0.0
    return sum(1 for r in ranks if r.ranks[strategy] is not None and r.ranks[strategy] <= k) / len(ranks)


def render(ranks: list[ItemRank], ks: tuple[int, ...]) -> str:
    strategies = tuple(ranks[0].ranks) if ranks else STRATEGIES
    lines = ["| ID | PDF page | " + " | ".join(strategies) + " | Domanda |", "| --- | --- |" + " ---: |" * len(strategies) + " --- |"]
    for r in ranks:
        cells = [str(r.ranks[s]) if r.ranks[s] is not None else "—" for s in strategies]
        lines.append(f"| {r.id} | {', '.join(map(str, r.expected_pdf_pages))} | " + " | ".join(cells) + f" | {r.question} |")
    lines += ["", "| recall@k | " + " | ".join(strategies) + " |", "| --- |" + " ---: |" * len(strategies)]
    for k in ks:
        lines.append(f"| @{k} | " + " | ".join(f"{recall_at(ranks, s, k):.2f}" for s in strategies) + " |")
    lines.append(f"\n{len(ranks)} items with a gold page.")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sme-chatbot-eval-retrieval",
        description="Rank of the gold page per question under dense / lexical / hybrid retrieval (no LLM).",
    )
    parser.add_argument("--dataset", action="append", help="A *-domande.csv (repeatable; default: all in $EVAL_DATASETS_DIR)")
    parser.add_argument("--only", default=None, help="Subset, e.g. Q01,Q05-Q08")
    parser.add_argument("--depth", type=int, default=20, help="Ranks reported per strategy (default 20)")
    parser.add_argument("--page-offset", type=int, default=10)
    parser.add_argument("--page-tolerance", type=int, default=2)
    parser.add_argument("--json", type=Path, default=None, help="Also write the ranks as JSON here")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING)
    args = build_arg_parser().parse_args(argv)

    from sme_chatbot.tools import docsvc_rag

    error = docsvc_rag._ensure_loaded()
    if error:
        print(error, file=sys.stderr)
        return 1
    if docsvc_rag._get_lexical() is None:
        print("warning: no lexical index; the lexical/hybrid columns equal dense-only.", file=sys.stderr)

    if config.RERANKER_MODEL and docsvc_rag._get_reranker(wait=True) is None:
        print(f"warning: reranker {config.RERANKER_MODEL} not loaded; no reranked column.", file=sys.stderr)

    ranks: list[ItemRank] = []
    try:
        paths = [Path(p) for p in args.dataset] if args.dataset else discover_datasets()
        for path in paths:
            items = load_dataset(path).items
            if args.only:
                items = tuple(parse_only(args.only, items))
            scored = [item for item in items if item.gold_pages]
            for item_id, ids in ambiguous_documents(scored, docsvc_rag._collection).items():
                print(
                    f"warning: {path.name} {item_id}: Documento names {len(ids)} documents "
                    f"({', '.join(ids)}); give it a Document ID.",
                    file=sys.stderr,
                )
            ranks += [
                rank_item(item, args.depth, offset=args.page_offset, tolerance=args.page_tolerance)
                for item in items
                if item.gold_pages
            ]
    except DatasetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(render(ranks, tuple(k for k in DEFAULT_KS if k <= args.depth)))
    if args.json:
        args.json.write_text(json.dumps([asdict(r) for r in ranks], indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
