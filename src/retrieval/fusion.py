"""
Reciprocal Rank Fusion (RRF).

Why RRF over weighted linear combination:
  BM25 scores and cosine similarities are on completely different scales.
  Normalising them requires per-domain tuning. RRF uses only rank position,
  making it robust with zero configuration — the right default for multi-tenant
  onboarding where you can't tune per-tenant.

Algorithm:
  score(d) = Σ_i  1 / (k + rank_i(d))
  where k=60 (prevents high-rank results from dominating; empirically best).

Multiple result lists can be passed (e.g. 3 query variants × 2 backends = 6 lists).
Documents appearing in multiple lists accumulate higher scores.
"""

from __future__ import annotations

from src.retrieval.searcher import SearchResult


class RRFusion:

    def __init__(self, k: int = 60) -> None:
        self._k = k

    def fuse(self, *result_lists: list[SearchResult]) -> list[SearchResult]:
        """
        Fuse an arbitrary number of ranked result lists into one.

        Returns:
            Deduplicated, RRF-scored list sorted by descending score.
        """
        scores: dict[str, float]       = {}
        best:   dict[str, SearchResult] = {}

        for result_list in result_lists:
            for rank, result in enumerate(result_list, start=1):
                key = result.chunk_id
                scores[key] = scores.get(key, 0.0) + 1.0 / (self._k + rank)
                # Keep the copy with the highest individual score for payload
                if key not in best or result.score > best[key].score:
                    best[key] = result

        fused = sorted(best.values(), key=lambda r: scores[r.chunk_id], reverse=True)

        # Write back the RRF-derived score so downstream stages see a meaningful score
        for result in fused:
            result.score = scores[result.chunk_id]

        return fused
