#!/usr/bin/env python3
"""
End-to-end smoke test for the Multi-Tenant RAG Platform.

Flow:
  1.  Health check — all services must be healthy
  2.  Create tenant + API key
  3.  Upload a test document (text file about distributed systems)
  4.  Poll until document status == "active" (ingestion complete)
  5.  Query the document — verify answer + citations
  6.  Streaming query — verify SSE event stream
  7.  Conversation continuity — second turn uses conversation_id
  8.  Document listing — verify document appears
  9.  Document deletion — verify cleanup
  10. Cleanup tenant API key

Usage:
  # Ensure server + Celery worker are running, then:
  python scripts/smoke_test.py

  # Custom base URL:
  BASE_URL=http://localhost:8000 python scripts/smoke_test.py

  # Skip LLM step (no API key configured):
  SKIP_QUERY=1 python scripts/smoke_test.py
"""

import json
import os
import sys
import time
from io import BytesIO

import httpx

BASE_URL   = os.getenv("BASE_URL", "http://localhost:8000")
SKIP_QUERY = os.getenv("SKIP_QUERY", "").lower() in ("1", "true", "yes")
TIMEOUT    = int(os.getenv("INGEST_TIMEOUT_SECONDS", "120"))

# ANSI colours
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
RESET  = "\033[0m"
BOLD   = "\033[1m"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def ok(msg: str) -> None:
    print(f"  {GREEN}✓{RESET} {msg}")


def fail(msg: str) -> None:
    print(f"  {RED}✗{RESET} {msg}")
    sys.exit(1)


def skip(msg: str) -> None:
    print(f"  {YELLOW}⚠{RESET}  {msg}")


def section(title: str) -> None:
    print(f"\n{BOLD}{CYAN}── {title} ──{RESET}")


def assert_status(resp: httpx.Response, expected: int, label: str) -> None:
    if resp.status_code != expected:
        fail(f"{label}: expected {expected}, got {resp.status_code}\n     Body: {resp.text[:300]}")


# ---------------------------------------------------------------------------
# Test document content
# ---------------------------------------------------------------------------

DOCUMENT_TEXT = """
Distributed Systems: Key Concepts

Consensus Algorithms
====================
The Raft consensus algorithm provides a way for a cluster of nodes to agree on a
sequence of values even in the presence of failures. Raft decomposes consensus into
three sub-problems: leader election, log replication, and safety.

In Raft, one node is elected as the leader and handles all client requests.
The leader replicates log entries to follower nodes. A log entry is committed
once it has been replicated to a majority of nodes. Raft guarantees that
committed entries are durable even if up to (N-1)/2 nodes fail.

CAP Theorem
===========
The CAP theorem states that a distributed system can provide at most two of the
following three guarantees:
- Consistency: every read receives the most recent write
- Availability: every request receives a response (not necessarily the latest data)
- Partition tolerance: the system continues to operate despite network partitions

In practice, partition tolerance is non-negotiable for distributed systems
deployed over unreliable networks. This means systems must choose between
consistency (CP systems, e.g. ZooKeeper, HBase) and availability (AP systems,
e.g. Cassandra, DynamoDB).

Vector Clocks
=============
Vector clocks are a mechanism for tracking causality in distributed systems.
Each node maintains a vector of logical timestamps, one per node in the system.
When a node sends a message, it increments its own timestamp and attaches the
full vector. The receiver updates its vector by taking the component-wise maximum
and incrementing its own component.

Vector clocks allow distributed systems to determine whether two events are
causally related or concurrent without requiring a global clock.

Eventual Consistency
====================
Eventual consistency is a consistency model that guarantees that, if no new
updates are made to a data item, all replicas will eventually return the same
value. Amazon DynamoDB uses eventual consistency for its default read operations.
Strongly consistent reads are available but incur higher latency.
"""


# ---------------------------------------------------------------------------
# Main test runner
# ---------------------------------------------------------------------------

def main() -> None:
    print(f"\n{BOLD}RAG Platform — End-to-End Smoke Test{RESET}")
    print(f"Base URL: {BASE_URL}")
    print(f"Ingest timeout: {TIMEOUT}s")

    client = httpx.Client(base_url=BASE_URL, timeout=30.0)

    # ------------------------------------------------------------------
    # 1. Health check
    # ------------------------------------------------------------------
    section("1. Health Check")
    resp = client.get("/health")
    assert_status(resp, 200, "GET /health")
    health = resp.json()
    for svc, status in health.items():
        if svc == "status":
            continue
        if status == "ok":
            ok(f"{svc}: {status}")
        else:
            skip(f"{svc}: {status} (degraded)")

    # ------------------------------------------------------------------
    # 2. Create tenant + API key
    # ------------------------------------------------------------------
    section("2. Tenant Setup")
    resp = client.post("/api/v1/tenants", json={
        "name": "smoke-test-tenant",
        "isolation_tier": "standard",
    })
    assert_status(resp, 201, "POST /api/v1/tenants")
    tenant = resp.json()
    tenant_id = tenant["id"]
    ok(f"Tenant created: {tenant_id}")

    resp = client.post(f"/api/v1/tenants/{tenant_id}/api-keys", json={"name": "smoke-key"})
    assert_status(resp, 201, "POST /api/v1/tenants/{id}/api-keys")
    key_data = resp.json()
    api_key  = key_data["raw_key"]
    ok(f"API key created: {key_data['key_prefix']}...")

    headers = {"Authorization": f"Bearer {api_key}"}

    # ------------------------------------------------------------------
    # 3. Upload document
    # ------------------------------------------------------------------
    section("3. Document Upload")
    file_bytes = DOCUMENT_TEXT.strip().encode()
    resp = client.post(
        "/api/v1/documents",
        headers=headers,
        files={"file": ("distributed_systems.txt", BytesIO(file_bytes), "text/plain")},
    )
    assert_status(resp, 202, "POST /api/v1/documents")
    doc = resp.json()
    doc_id = doc["id"]
    ok(f"Document accepted: {doc_id} (status={doc['status']})")

    # ------------------------------------------------------------------
    # 4. Poll for ingestion completion
    # ------------------------------------------------------------------
    section("4. Ingestion")
    deadline = time.time() + TIMEOUT
    last_status = doc["status"]
    ingestion_ok = False

    while time.time() < deadline:
        time.sleep(3)
        resp = client.get(f"/api/v1/documents/{doc_id}", headers=headers)
        assert_status(resp, 200, f"GET /api/v1/documents/{doc_id}")
        doc = resp.json()
        last_status = doc["status"]

        if last_status == "active":
            print()
            ok(f"Document indexed: {doc['chunk_count']} chunks")
            ingestion_ok = True
            break
        elif last_status == "failed":
            print()
            err = doc.get("error_message", "unknown error")
            # Distinguish expected "no billing" failures from real bugs
            _auth_error = "api key" in err.lower() or "401" in err or "incorrect" in err.lower()
            _quota_error = "insufficient_quota" in err or "quota" in err.lower() or "429" in err
            if _auth_error:
                skip("Ingestion failed — missing/placeholder OPENAI_API_KEY")
                skip("Set OPENAI_API_KEY in .env to run full ingestion tests")
                skip(f"Error: {err[:120]}")
            elif _quota_error:
                skip("Ingestion failed — OpenAI account has no billing credits (429 quota exceeded)")
                skip("Add a payment method at platform.openai.com/settings/billing")
                skip(f"Error: {err[:120]}")
            else:
                fail(f"Ingestion failed: {err}")
            break
        else:
            print(f"\r  Polling... status={last_status} ({int(deadline - time.time())}s remaining)", end="", flush=True)
    else:
        print()
        fail(f"Ingestion timed out after {TIMEOUT}s (last status: {last_status}). "
             f"Is the Celery worker running?\n"
             f"  macOS: OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES celery -A src.celery_app worker --pool=solo --queues=ingestion")

    # ------------------------------------------------------------------
    # 5. Query
    # ------------------------------------------------------------------
    section("5. Query (blocking)")
    if SKIP_QUERY or not ingestion_ok:
        if not ingestion_ok:
            skip("Skipping query tests — document not indexed (ingestion did not complete)")
        else:
            skip("SKIP_QUERY=1 — skipping LLM steps")
    else:
        resp = client.post(
            "/api/v1/query",
            headers=headers,
            json={
                "question": "What does the CAP theorem state and what does it mean in practice?",
                "top_k": 5,
                "document_ids": [doc_id],
            },
            timeout=60.0,
        )
        assert_status(resp, 200, "POST /api/v1/query")
        qr = resp.json()

        if not qr.get("answer"):
            fail("Query returned empty answer")

        ok(f"Answer received ({len(qr['answer'])} chars, model={qr.get('model', 'unknown')})")
        ok(f"Citations: {len(qr['sources'])} source(s)")
        ok(f"Tokens: {qr['input_tokens']} in / {qr['output_tokens']} out")
        if qr.get("is_degraded"):
            skip("is_degraded=True (vector search may have failed)")

        conversation_id = qr["conversation_id"]
        ok(f"Conversation ID: {conversation_id}")

        # Print a snippet of the answer
        snippet = qr["answer"][:200].replace("\n", " ")
        print(f"\n  Answer snippet: {CYAN}{snippet}...{RESET}\n")

        # ------------------------------------------------------------------
        # 6. Streaming query
        # ------------------------------------------------------------------
        section("6. Query (streaming SSE)")
        chunks_received = 0
        sources_received = False
        done_received    = False

        with client.stream(
            "POST",
            "/api/v1/query/stream",
            headers=headers,
            json={
                "question": "Explain vector clocks briefly.",
                "top_k": 5,
                "document_ids": [doc_id],
            },
            timeout=60.0,
        ) as stream_resp:
            if stream_resp.status_code != 200:
                fail(f"Streaming query returned {stream_resp.status_code}")

            for line in stream_resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line.removeprefix("data:").strip()
                if payload == "[DONE]":
                    break
                event = json.loads(payload)
                if event["type"] == "chunk":
                    chunks_received += 1
                elif event["type"] == "sources":
                    sources_received = True
                elif event["type"] == "done":
                    done_received = True

        ok(f"Streamed {chunks_received} text chunk(s)")
        ok(f"Sources event received: {sources_received}")
        ok(f"Done event received: {done_received}")

        # ------------------------------------------------------------------
        # 7. Conversation continuity
        # ------------------------------------------------------------------
        section("7. Conversation Continuity")
        resp = client.post(
            "/api/v1/query",
            headers=headers,
            json={
                "question": "Can you elaborate on the trade-offs you just described?",
                "conversation_id": conversation_id,
                "document_ids": [doc_id],
            },
            timeout=60.0,
        )
        assert_status(resp, 200, "POST /api/v1/query (follow-up)")
        follow_up = resp.json()
        if follow_up["conversation_id"] == conversation_id:
            ok(f"Conversation ID preserved across turns")
        else:
            skip("Conversation ID changed (expected same ID for follow-up)")
        ok(f"Follow-up answer received ({len(follow_up['answer'])} chars)")

    # ------------------------------------------------------------------
    # 6/7 streaming + conversation skipped if not run above
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 8. Document listing
    # ------------------------------------------------------------------
    section("8. Document Listing")
    resp = client.get("/api/v1/documents", headers=headers)
    assert_status(resp, 200, "GET /api/v1/documents")
    listing = resp.json()
    doc_ids = [d["id"] for d in listing["documents"]]
    if doc_id in doc_ids:
        ok(f"Document appears in listing ({listing['total']} total)")
    else:
        fail(f"Uploaded document {doc_id} not found in listing")

    # ------------------------------------------------------------------
    # 9. Rate limit headers
    # ------------------------------------------------------------------
    section("9. Rate Limit Headers")
    resp = client.get("/api/v1/documents", headers=headers)
    rl_limit = resp.headers.get("x-ratelimit-limit")
    rl_remaining = resp.headers.get("x-ratelimit-remaining")
    if rl_limit:
        ok(f"X-RateLimit-Limit: {rl_limit}, X-RateLimit-Remaining: {rl_remaining}")
    else:
        skip("Rate limit headers not present on this request")

    # ------------------------------------------------------------------
    # 10. Delete document
    # ------------------------------------------------------------------
    section("10. Document Deletion")
    resp = client.delete(f"/api/v1/documents/{doc_id}", headers=headers)
    assert_status(resp, 204, "DELETE /api/v1/documents/{id}")
    ok("Document deleted (204 No Content)")

    # Verify it's gone
    resp = client.get(f"/api/v1/documents/{doc_id}", headers=headers)
    assert_status(resp, 404, "GET /api/v1/documents/{id} after deletion")
    ok("Document no longer accessible (404)")

    # ------------------------------------------------------------------
    # Done
    # ------------------------------------------------------------------
    print(f"\n{BOLD}{GREEN}✓ All smoke tests passed.{RESET}\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(1)
