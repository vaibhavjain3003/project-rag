# HLD: Multi-Tenant Enterprise RAG Platform

## Context

We are building a multi-tenant enterprise RAG (Retrieval-Augmented Generation) platform serving legal firms, financial institutions, healthcare companies, and SaaS enterprises. Each tenant can have 10M+ documents, 100K+ daily queries, and strict data isolation requirements. This plan covers the full architecture with detailed trade-offs for every decision.

---

## What is RAG? (Prerequisite Knowledge)

**RAG = Retrieval-Augmented Generation.** LLMs like Claude/GPT are trained on public data up to a cutoff date. They don't know your company's internal documents. RAG fixes this by:

1. **Indexing** your documents: parse them, split into chunks, convert to vectors (embeddings), store in a vector database
2. **Retrieving** relevant chunks when a user asks a question (vector similarity search + keyword search)
3. **Generating** an answer using the LLM with the retrieved chunks as context

Think of it as an open-book exam: the LLM looks up your documents before answering.

**Why ingestion quality matters most:** If chunks are too large, metadata is missing, or embeddings are low quality, retrieval returns irrelevant results and no amount of prompt engineering can fix it. Garbage in, garbage out.

---

## Part 1: Document Ingestion Pipeline

### 1.1 Task Orchestration (How to manage async document processing)

**What it is:** When a document is uploaded, you don't process it synchronously (make the user wait). You drop a message onto a queue and worker processes pick it up. A task orchestrator manages multi-step workflows (parse -> chunk -> embed -> index), handles retries, and tracks progress.

| Option | Throughput | Workflow Support | Retry/DLQ | Ops Complexity | Vendor Lock-in |
|--------|-----------|-----------------|-----------|---------------|---------------|
| **BullMQ (Redis)** | 10-50K msgs/sec | Manual chaining | Built-in | Low | None |
| **Apache Kafka** | Millions msgs/sec | None built-in | Manual | High | None |
| **AWS SQS + Step Functions** | ~3K msgs/sec | Native DAG | Built-in | Low | AWS |
| **Temporal** | 10-50K tasks/sec | Native (workflows-as-code) | Built-in | Medium | Low |

**Recommendation: Temporal**

Our ingestion is inherently multi-step (parse -> metadata -> chunk -> embed -> index). Each step can fail independently. Temporal treats workflows as durable code -- you write the pipeline as a normal async function, and Temporal guarantees it runs to completion even through crashes. If Step 4 (embedding) fails, Temporal retries just that step with exponential backoff. If a worker crashes mid-Step-3, Temporal replays from the beginning but skips completed steps.

For teams wanting simplicity: **BullMQ** is the pragmatic alternative with lowest ops overhead.

### 1.2 Document Parsing (How to extract text from files)

**What it is:** Extracting actual text content from binary/structured formats (PDF, DOCX, HTML). PDFs are surprisingly complex -- text is positioned character by character, not stored as flowing paragraphs.

| Option | Format Coverage | Layout Awareness | Table Extraction | Cost | Maintenance |
|--------|---------------|-----------------|-----------------|------|-------------|
| **Apache Tika** | 1000+ formats | Basic (flattens structure) | Poor | Free | Low (stable) |
| **Unstructured.io** | PDF, DOCX, HTML, images, email | Excellent (preserves headings, tables, lists) | Good | Free/Paid | Medium |
| **LlamaParse** | Primarily PDFs | Excellent (AI-driven) | Best-in-class | Paid API | None (managed) |
| **Custom parsers** | You build what you need | Varies | Varies | Free | High |

**Recommendation: Unstructured.io primary, LlamaParse fallback for complex PDFs**

For RAG, layout-aware parsing is critical. A heading like "Section 4: Liability" tells the chunker where a new topic starts. Unstructured.io preserves structure as typed elements (Title, NarrativeText, Table, ListItem), which feeds directly into intelligent chunking. Tika flattens this structure.

### 1.3 OCR Strategy (How to handle scanned PDFs)

**What it is:** OCR (Optical Character Recognition) converts images of text into machine-readable text. Many enterprise docs are scanned PDFs -- someone fed paper through a scanner, creating a PDF that's just images.

| Option | Accuracy (printed) | Table Extraction | Cost | Infrastructure |
|--------|-------------------|-----------------|------|---------------|
| **Tesseract** | 95-98% (clean scans) | Poor | Free | CPU |
| **AWS Textract** | 99%+ | Excellent | $1.50/1000 pages | Managed |
| **Google Document AI** | 99%+ | Excellent | Similar to Textract | Managed |
| **PaddleOCR** | 97-99% | Moderate | Free | GPU preferred |

**Recommendation: Tiered approach -- Tesseract default, Textract for high-value docs**

Detection heuristic: Extract text from each page. If a page yields <50 characters but has images, flag it for OCR. Most scanned docs are clean prints where Tesseract is adequate (80% of cases). For critical docs (legal contracts, financial statements), tenants opt into Textract.

### 1.4 Chunking Strategy (MOST CRITICAL DECISION)

**What it is:** Splitting documents into smaller pieces for individual storage, embedding, and retrieval. Users retrieve *chunks*, not whole documents. Chunks must be large enough for meaningful context but small enough for precise retrieval.

| Option | Retrieval Quality | Speed | Cost | Consistency |
|--------|------------------|-------|------|-------------|
| **Fixed-size** (N chars with overlap) | Poor (splits mid-sentence) | Fastest | Lowest | Uniform size |
| **Recursive character** (split on paragraph, then sentence, then word boundaries) | Moderate | Fast | Low | Mostly uniform |
| **Semantic chunking** (split at topic boundaries using embeddings) | Good | Slow (embedding calls during chunking) | High | Variable |
| **Document-structure-aware** (use headings/sections as boundaries) | Excellent | Fast | Low | Variable |

**Recommendation: Document-structure-aware chunking with contextual headers**

Since we use Unstructured.io (which outputs typed elements), we leverage document structure directly. This is the sweet spot: semantically coherent chunks without the cost of semantic chunking.

**The contextual header trick** (from Anthropic's "contextual retrieval" research): Each chunk gets a header summarizing its position: `[Document: Master Services Agreement | Section: 4. Liability | Page: 7-8]`. This dramatically improves retrieval quality at near-zero cost.

**Parameters:**
- Target chunk size: 512 tokens (embedding model sweet spot)
- Max chunk size: 1024 tokens (hard limit)
- Min chunk size: 100 tokens (below this, merge with adjacent)
- Overlap: 50 tokens between consecutive chunks
- Tables: Never split across chunks
- Code blocks: Never split mid-block

### 1.5 Embedding Models (How to convert text to vectors)

**What it is:** An embedding model converts text into a fixed-size array of numbers (a "vector", typically 768-3072 dimensions). Semantically similar texts produce vectors that are close together. This is what makes semantic search work.

**Important concept -- Asymmetric embeddings:** Many models use different processing for "documents" vs "queries". You must pass `input_type: "document"` at ingestion and `input_type: "query"` at search time. Getting this wrong silently degrades quality.

| Option | Quality (MTEB) | Dimensions | Cost per 1M tokens | Max Input | Data Residency |
|--------|---------------|------------|--------------------|-----------| --------------|
| **OpenAI text-embedding-3-large** | Very good | 3072 (truncable to 256/1024) | $0.13 | 8K tokens | Data sent to OpenAI |
| **Cohere embed-v4** | Excellent | 1024 | ~$0.10 | 512 tokens | Data sent to Cohere |
| **Voyage voyage-3-large** | Excellent (best for domain-specific) | 1024 | ~$0.12 | 32K tokens | Data sent to Voyage |
| **Self-hosted (BGE-M3)** | Good | 1024 | GPU infra only | 8K tokens | Stays on your infra |

**Recommendation: Voyage AI voyage-3-large as default, architecture supports per-tenant model choice**

For legal/finance/healthcare domains where precision matters, Voyage AI leads benchmarks on domain-specific retrieval. Its 32K token input handles larger chunks. But the critical decision: **design the system so embedding model choice is per-tenant config**. Some tenants need data residency (self-hosted), others want cost optimization.

### 1.6 Vector Database (Where to store and search vectors)

**What it is:** A specialized database for storing vectors and performing fast "nearest neighbor" search -- given a query vector, find the K closest stored vectors. This is the core data structure that makes RAG work.

| Option | Multi-Tenancy | Scale | Hybrid Search | Ops Complexity | Cost |
|--------|--------------|-------|--------------|---------------|------|
| **pgvector** | Manual (tenant_id column) | ~5-10M vectors | Manual | Low (just Postgres) | Low |
| **Qdrant** | Native (collections or payload filtering) | Billions | Sparse+dense in same query | Medium | Medium |
| **Weaviate** | Native built-in | Billions | Native BM25+vector | Medium | Medium |
| **Pinecone** | Namespaces (native) | Auto-scales | Sparse+dense | None (managed) | High |
| **Milvus** | Partitions (native) | Billions (distributed) | Sparse+dense | High | Medium |

**Recommendation: Qdrant**

At 10M+ docs/tenant (potentially 500M+ total vectors), pgvector won't scale. Qdrant fits because:
1. Collection-per-tenant maps perfectly to our isolation model
2. Scalar quantization reduces memory 4x with ~1-2% recall loss
3. Supports sparse+dense vectors in same collection (hybrid search)
4. Rust-based performance (consistently near the top in benchmarks)
5. Open source, no vendor lock-in

### 1.7 Raw Document Storage

**Recommendation: S3 (or MinIO for self-hosted).** This is essentially a non-decision -- object storage is universally correct for files at scale.

Key path convention:
```
s3://rag-documents/{tenant_id}/raw/{document_id}/{version}/{filename}
s3://rag-documents/{tenant_id}/parsed/{document_id}/{version}/parsed.json
s3://rag-documents/{tenant_id}/chunks/{document_id}/{version}/chunks.json
```

Storing intermediate artifacts (parsed text, chunks) enables re-indexing without re-parsing.

### 1.8 Retry / DLQ Strategy

Not all errors are retryable:
- **Transient (API 503, timeout):** Exponential backoff, up to 5 retries
- **Rate limited (429):** Respect Retry-After header, backoff with jitter
- **Corrupt input (invalid PDF):** Send to DLQ immediately
- **Partial failure (OCR fails on 1 page):** Retry that page, index the rest
- **Code bug (null pointer):** DLQ, requires code fix

With Temporal, retry policies are per-activity and non-retryable error types go to DLQ (failed workflow state) automatically.

### 1.9 Document Versioning -- Blue-Green Approach

When a new version is uploaded:
1. Keep old chunks serving queries while processing new version
2. Process new version fully (parse, chunk, embed, index) -- chunks tagged with `version: N+1`
3. Atomically flip: update metadata so queries hit version N+1
4. After grace period (1 hour), delete old chunks from vector DB

**Result:** Users always see either old or new version, never a gap.

### 1.10 Idempotency -- Three Layers

| Layer | Where | How |
|-------|-------|-----|
| **Content hash** | Upload time | SHA-256 of raw file bytes. Exact same file? Return existing doc. |
| **Workflow ID** | Temporal | Deterministic ID: `ingest-{tenant}-{doc}-v{version}`. Duplicate rejected. |
| **Upsert** | Vector DB | Deterministic chunk IDs: `uuid5(doc_id:version:chunk_index)`. Overwrites, no duplicates. |

### 1.11 Incremental Re-indexing

Each tenant has a `processing_config_version`. Each document records which version it was processed with. When config changes (new embedding model, new chunk size), a background job:
1. Finds documents with older config versions
2. Determines what changed (embedding only? chunking? parsing?)
3. Re-processes only the necessary steps (e.g., just re-embed if only embedding model changed -- skip parsing/chunking using stored artifacts from S3)
4. Uses low-priority queue to avoid starving real-time ingestion

### End-to-End Ingestion Flow (Example: 20-page scanned PDF)

```
t=0ms    Upload: SHA-256 check, generate doc_id, upload to S3, create PG record, start Temporal workflow, return 202 Accepted
t=1s     Parse: Unstructured.io extracts text, detects 5 scanned pages -> send to Textract
t=31s    Metadata: Language detection, LLM category classification, file metadata extraction
t=33s    Chunk: Structure-aware chunking -> 42 chunks with contextual headers
t=34s    Embed: Voyage AI embeds 42 chunks (batch call) + BM25 sparse vectors
t=37s    Index: Upsert to Qdrant with deterministic chunk IDs + metadata payloads
t=39s    Activate: Update PG status to "active", schedule old version cleanup
~40 seconds total for 20-page scanned PDF. 5-page text PDF: ~10 seconds.
```

---

## Part 2: RAG Query System

### 2.1 Semantic Search -- Distance Metrics

**Recommendation: Dot Product with normalized embeddings.** Modern models (OpenAI, Cohere, Voyage, BGE) output normalized vectors. Dot product = cosine similarity with less computation.

### 2.2 BM25 / Keyword Search

**What it is:** BM25 (Best Matching 25) is a keyword-based search scoring algorithm using term frequency, inverse document frequency, and document length normalization. It does NOT understand meaning -- it counts words.

**Why you need BM25 alongside vector search:**
- Exact terms: "Section 12.3.b" -- vector search misses section numbers
- Proper nouns: "Acme Corp", case numbers, product codes
- Rare domain terms: "estoppel", "thrombocytopenia" -- poorly captured by embeddings
- Negation: "contracts WITHOUT arbitration" -- vectors conflate presence/absence

| Option | Maturity | Scale | Ops Burden | Hybrid Support | Cost |
|--------|---------|-------|-----------|---------------|------|
| **Elasticsearch** | Highest | Excellent | High | Manual (separate system) | High |
| **OpenSearch** | High | Excellent | High (managed reduces this) | Manual + k-NN plugin | Medium |
| **Vector DB built-in** (Qdrant/Weaviate) | Medium | Good | Low | Native | Low |
| **PostgreSQL/ParadeDB** | Low-Medium | Fair | Low | Manual | Low |

**Recommendation: OpenSearch (Managed)**

At 10M+ docs/tenant with enterprise SLAs, a dedicated search engine is the safer bet. OpenSearch is truly open-source (Apache 2.0), AWS-managed service removes ops burden, and index-per-tenant provides isolation.

### 2.3 Hybrid Retrieval -- Combining BM25 + Vector

**What it is:** Run BOTH keyword and semantic search, then combine results. The challenge: BM25 scores and vector scores are on completely different scales.

| Method | Tuning Required | Score Sensitivity | Robustness |
|--------|----------------|------------------|-----------|
| **Reciprocal Rank Fusion (RRF)** | None (k=60) | Rank only | High |
| **Weighted Linear Combination** | Per-domain alpha tuning | Full scores (needs normalization) | Medium |
| **Learned Fusion** | Training data | Full features | Variable |
| **Disjunctive Merge** (union + re-rank) | None | Deferred to re-ranker | Depends |

**Recommendation: RRF as default, weighted linear as per-tenant override**

RRF works well out of the box with zero tuning. A document ranked #1 in BM25 and #3 in vector search gets a combined score based on rank positions, not raw scores. This is critical for multi-tenant onboarding -- you can't tune fusion weights for each new tenant.

### 2.4 Query Rewriting

**What it is:** Transforming the user's question into better search queries. Users rarely write the perfect query.

| Technique | Latency | Best For | Weakness |
|-----------|---------|---------|---------|
| **HyDE** (generate hypothetical answer, embed that) | +200-500ms | Abstract/conceptual queries | Entity-specific queries |
| **Query Decomposition** (break into sub-questions) | +300-800ms | Complex multi-part/comparison questions | Simple factual queries |
| **Step-Back Prompting** (ask more general question) | +200-500ms | "Why" and "how" questions | Specific lookups |
| **Multi-Query** (generate paraphrases) | +100-300ms | Terminology mismatch | Redundant results |

**Recommendation: Adaptive pipeline**

1. **Always:** Conversation context resolution (resolve "that contract" -> "Acme Corp MSA")
2. **Route by query type** (using a fast LLM classifier, ~100ms):
   - Simple factual -> Multi-Query (2-3 variants)
   - Complex comparison -> Query Decomposition
   - Abstract/conceptual -> HyDE
   - Default -> Multi-Query (safest general-purpose)

### 2.5 Re-ranking

**What it is:** Initial retrieval (BM25 + vector) is fast but approximate. Re-ranking is a second pass using a more powerful **cross-encoder** model that reads each (query, chunk) pair together, understanding how every word in the query relates to every word in the document. Much more accurate but slower.

Analogy: Bi-encoder (vector search) = judging a book by its summary. Cross-encoder (re-ranking) = reading the full book with the question in mind.

| Option | Accuracy | Latency | Cost | Privacy |
|--------|---------|---------|------|---------|
| **Cohere Rerank** | Highest | 100-200ms | $1/1K queries | Low (data sent externally) |
| **Self-hosted BGE-reranker-v2-m3** | High | 50-150ms | GPU infra | High (data stays internal) |
| **ColBERT** | Medium-High | 20-50ms | Storage + GPU | High |
| **LLM-as-Reranker** | Highest | 1-3s | Very High | Varies |

**Recommendation: Self-hosted BGE-reranker-v2-m3 default, Cohere Rerank as premium add-on**

For enterprise tenants in legal/healthcare/finance, data privacy is non-negotiable. Self-hosting ensures chunks never leave infrastructure. BGE-reranker benchmarks within 2-3% of Cohere. Deploy via NVIDIA Triton on 2-4 A10G GPUs.

### 2.6 Context Window Optimization

**What it is:** Fitting the RIGHT amount of the RIGHT information into the LLM's input. Even with large context windows (200K for Claude), you should NOT dump everything because: (a) cost scales with tokens, (b) latency increases, (c) LLMs perform WORSE with irrelevant context ("lost in the middle" problem).

| Strategy | LLM Calls | Latency | Cost | Best For |
|----------|----------|---------|------|---------|
| **Stuff** (concatenate all) | 1 | Lowest | Lowest | When context fits |
| **Map-Reduce** (process batches, combine) | N+1 | Medium | Highest | Large context, parallel |
| **Refine** (iteratively improve answer) | N | Highest | High | Sequential refinement |
| **Token-Budgeted Stuffing** (fill budget with best chunks) | 1 | Low | Low | Most queries (90%) |

**Recommendation: Token-Budgeted Stuffing default, Map-Reduce for complex multi-doc queries**

- Default budget: 12K tokens for context
- Chunk ordering: Best chunks at beginning AND end ("lost in the middle" mitigation)
- Adaptive: Simple queries get 6K, complex multi-doc get 20K
- Fallback to Map-Reduce when 3+ sub-queries return chunks from different documents

### 2.7 Citation Support

**Recommendation: Structured output with post-generation validation**

1. Label each chunk with `[SRC_N | Document: X | Page: Y | Section: Z]`
2. Instruct LLM to cite with `[SRC_N]` inline and provide supporting quotes
3. Post-generation: verify each `source_id` exists in context, verify `supporting_quote` matches chunk text (fuzzy match)
4. Flag or remove invalid citations
5. If tenant uses Claude, additionally leverage Claude's native citation feature

### 2.8 Multi-Document Synthesis

**Recommendation: Adaptive strategy**
- 2-5 docs, context fits -> Single-pass stuffing
- 5+ docs or exceeds budget -> Map-Reduce (parallel extraction per doc, then synthesis)
- Comparison questions -> Structured extraction with schema, then narrative synthesis

### 2.9 Conversation Memory

| Strategy | Token Cost | Info Retention | Scale |
|----------|-----------|---------------|-------|
| **Full History** | Unbounded | 100% | Poor |
| **Sliding Window** (last N turns) | Bounded | Low for old turns | Good |
| **Summary** (compress old history) | Bounded | Medium | Good |
| **Hybrid** (entity store + summary + sliding window) | Bounded | High | Best |

**Recommendation: Hybrid Memory**

1. **Entity store:** current document, key terms, parties, clause numbers (instant coreference resolution without LLM call)
2. **Summary:** arc of conversation, conclusions reached (updated every 5 turns)
3. **Sliding window:** last 5 raw turns for immediate context

Stored in Redis (ephemeral, TTL-based) for the hot path, PostgreSQL for audit trail.

### 2.10 LLM Selection

**Recommendation: Multi-model architecture with per-tenant preferences**

| Task | Model | Rationale |
|------|-------|-----------|
| Query classification, rewriting, entity extraction | Claude Haiku 3.5 | Fast, cheap, high-volume |
| Answer generation (default) | Claude Sonnet 4 | Best balance of capability/speed/cost |
| Complex queries (multi-doc, legal analysis) | Claude Opus 4 | Maximum accuracy |
| Per-tenant override | Configurable | Some tenants require Azure OpenAI, self-hosted Llama, etc. |

Fallback chain: Opus -> Sonnet -> Haiku -> error (never silently downgrade without logging).

### 2.11 Caching Strategy

**Recommendation: Hierarchical cache**

| Layer | What | Cache Key | TTL | Savings |
|-------|------|-----------|-----|---------|
| **Semantic Query Cache** | Full query -> full answer | Embedding similarity > 0.95 (per-tenant) | 1 hour | Biggest (skips everything) |
| **Retrieval Cache** | Query -> retrieved chunks | hash(query_embedding + filters) | 30 min | Saves retrieval + re-ranking |
| **LLM Response Cache** | Full prompt -> LLM response | hash(full prompt) | 15 min | Saves LLM cost |

Invalidation: Document update -> invalidate cache entries citing chunks from that document.

### Complete Query Pipeline (Synchronous DAG with Async Side-Effects)

```
User Question
  |
  v
1. AUTH & TENANT RESOLUTION (5ms) -- identify tenant, load config, verify permissions
  |
  v
2. SEMANTIC CACHE CHECK (10ms) -- embed query, check per-tenant cache
  | (cache miss)
  v
3. CONVERSATION MEMORY (10ms) -- load entity store + summary + window, resolve references
  |
  v
4. QUERY REWRITING [Haiku] (100-200ms) -- classify query type, apply appropriate strategy
  |
  v (for each rewritten query, in parallel)
5. HYBRID RETRIEVAL (40ms parallel)
  |-- 5a. Vector Search (Qdrant, 30-50ms)  [parallel]
  |-- 5b. BM25 Search (OpenSearch, 20-40ms) [parallel]
  |-- 5c. Reciprocal Rank Fusion + Dedup (5ms)
  |
  v (top 50 candidates)
6. RE-RANKING [BGE-reranker] (50-150ms) -- cross-encoder scores each (query, chunk) pair
  |
  v (top 10-15 chunks)
7. CONTEXT WINDOW OPTIMIZATION (5ms) -- token budgeting, chunk ordering, expansion
  |
  v
8. LLM GENERATION [Sonnet/Opus] (500-2000ms) -- prompt with context, citations, instructions
  |
  v
9. POST-PROCESSING (10ms) -- validate citations, format response, confidence scoring
  |
  v
10. RESPOND (~1.5-2.5s total) --> ASYNC: update cache, update memory, log analytics
```

---

## Part 3: Multi-Tenant Architecture

### 3.1 Tenant Isolation Strategy

| Option | Isolation | Cost | Ops Complexity | Compliance |
|--------|----------|------|---------------|-----------|
| **Shared-everything** (tenant_id column) | Weak (missing WHERE = data leak) | Cheapest | Lowest | Poor (HIPAA/SOC2 scrutiny) |
| **Namespace-per-tenant** (schema/collection per tenant) | Strong logical | Moderate | Moderate | Good |
| **Database-per-tenant** (full isolation) | Strongest | Most expensive | Highest | Best |

**Recommendation: Hybrid tiered approach**

| Tier | Target | PostgreSQL | Vector DB | Notes |
|------|--------|-----------|-----------|-------|
| **Standard** | SaaS, small firms | Shared DB, per-tenant schema | Shared Qdrant, per-tenant collection | Cost-efficient |
| **Enterprise** | Legal, finance | Dedicated PG instance | Dedicated Qdrant cluster | Strong isolation |
| **Regulated** | Healthcare (HIPAA) | Dedicated everything, separate VPC | Dedicated cluster, separate region | Compliance-first |

Managed via a **Tenant Registry** (small central PostgreSQL) that maps each tenant to their connection details:
```
tenant_id | isolation_tier | pg_connection | vector_db_endpoint | region
```

### 3.2 Vector DB Tenant Isolation

**Defense in depth:** Even with separate collections, enforce at the application layer:

```python
class VectorDBGateway:
    """Every vector DB operation goes through this gateway.
    Collection name is derived from tenant_id, NOT from user input."""
    def search(self, tenant_id, query_vector, top_k):
        collection = self._resolve_collection(tenant_id)
        return self.qdrant_client.search(collection_name=collection, ...)
```

### 3.3 RBAC (Role-Based Access Control)

| Option | Flexibility | Learning Curve | Ops Burden |
|--------|-----------|---------------|-----------|
| **Casbin** | Flexible (RBAC, ABAC, ACL) | Low | None (embeds in app) |
| **OPA** | Very powerful | High (Rego language) | Medium (sidecar service) |
| **Custom tables** | Full control | Lowest | None |
| **Auth0/Clerk** | Managed, fast to start | Low | None |

**Recommendation: Casbin + PostgreSQL policy storage**

Lightweight, embeds in app, supports RBAC with multi-tenancy as first-class concept. Wrap behind an `AuthorizationService` interface so you can swap to OPA later if needed.

**Role hierarchy:**
- Platform: SuperAdmin, PlatformOps
- Per-tenant: TenantAdmin, Editor (upload + query), Analyst (query only), Viewer (read-only)

### 3.4 Rate Limiting

**Recommendation: Token Bucket algorithm in Redis**

Token bucket handles bursty traffic naturally (idle tenants have a full bucket). Redis provides atomic operations for distributed rate limiting.

```yaml
standard_tier:  { queries/min: 60,  docs/hour: 1000,  burst: 2x }
enterprise_tier: { queries/min: 600, docs/hour: 10000, burst: 3x }
```

Response headers: `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`, `Retry-After` (on 429).

### 3.5 Per-Tenant Quotas

Rate limits control speed; quotas control total consumption. Enforced via:
- **Hot path:** Redis atomic counters (sub-millisecond checks)
- **Durable storage:** Background flush to PostgreSQL every 30-60 seconds
- **Eventual consistency:** Acceptable for most quotas (brief overshoot self-corrects)

Quota dimensions: storage GB, document count, vectors, monthly queries, embedding tokens, LLM tokens, API keys, users.

### 3.6 Cost Tracking

Every billable operation emits a usage event to a **Kafka stream**:
```json
{ "tenant_id": "acme", "event_type": "llm_query", "input_tokens": 2500,
  "output_tokens": 800, "model": "claude-sonnet-4", "cost_usd": 0.0145 }
```

Aggregated into `tenant_usage_daily` table for billing. Kafka chosen for durability and replay (billing data can never be lost).

### 3.7 Authentication

**Recommendation: Dual approach**
- **Server-to-server:** API Keys (hashed with SHA-256 before storage, prefixed `rag_live_`/`rag_test_`)
- **User-facing apps:** JWT via OAuth 2.0/OIDC (short-lived tokens, supports SSO)
- **Internal services:** Mutual TLS

---

## Part 4: Scale & Reliability

### 4.1 Embedding Provider Failures

1. **Provider abstraction layer:** All providers implement `EmbeddingProvider` interface
2. **Circuit breaker:** 5 failures in 10s -> trip open -> 30s cooldown -> half-open test
3. **Fallback chain:** Primary provider -> retry with backoff -> BM25-only degraded mode

**Important caveat:** Different embedding models produce different vector spaces. You CANNOT mix embeddings from OpenAI and Cohere in the same collection. Fallback for queries = retry + BM25-only fallback, NOT a different embedding model.

### 4.2 Partial Ingestion Failures

**Checkpointed pipeline with state machine:**
```
PENDING -> PARSING -> CHUNKING -> EMBEDDING -> STORING -> INDEXED
                                    | (failure)
                              FAILED_EMBEDDING -> (retry from checkpoint)
```

Each stage checkpoints progress. Embedding processes in batches of 100; if batch 6 fails, resume from batch 6 on retry. After max retries -> PERMANENTLY_FAILED -> cleanup partial vectors, notify tenant.

### 4.3 Vector DB Downtime

1. **Qdrant cluster with replication factor 3** (every vector on 3 nodes)
2. **Degraded mode:** If vector DB down, fall back to BM25-only search with `is_degraded: true` flag
3. **Health checks** with proactive alerting

### 4.4 LLM Latency Spikes

1. **Always stream responses (SSE)** -- biggest UX improvement
2. **Timeouts:** 15s for primary model, 30s for fallback
3. **Fallback chain:** Opus -> Sonnet -> Haiku
4. **Semantic cache** for repeated queries
5. **Request hedging** (send to 2 providers, use first response) -- enterprise tier only (doubles cost)

### 4.5 Backpressure

1. **Queue depth monitoring:** <1K = green, 1-5K = yellow (auto-scale), >5K = red (reject new)
2. **KEDA auto-scaling:** Scale ingestion workers based on Kafka consumer lag
3. **Admission control:** Return 503 with Retry-After when overloaded
4. **Per-tenant fairness:** Enterprise tenants get priority processing

### 4.6 Horizontal Scaling

| Component | How | Scaling Signal |
|-----------|-----|---------------|
| API servers (FastAPI) | Stateless pods behind LB | CPU / request rate |
| Ingestion workers | Stateless Kafka consumers | Queue lag |
| Qdrant | Distributed mode, add nodes | Collection size / query latency |
| OpenSearch | Add data nodes | Index size / query latency |
| PostgreSQL | Read replicas (reads), Citus (writes) | Connection count / query latency |
| Redis | Cluster mode | Memory / operations/sec |

### 4.7 Observability

**Stack: OpenTelemetry + Prometheus + Grafana + Loki + Tempo**

- **Metrics (Prometheus):** Latency p50/p95/p99, throughput, error rates, queue depth -- all per-tenant
- **Logs (Loki):** Structured JSON, searchable
- **Traces (Tempo via OpenTelemetry):** End-to-end request tracing across all services
- **RAG-specific (LangFuse):** Retrieval quality, citation accuracy, answer faithfulness

Key alerts: p99 query latency > 5s, ingestion failure rate > 5%, embedding provider error > 1%, queue lag > 5000 messages, vector DB search latency > 500ms.

---

## Technology Stack Summary

| Component | Choice | Why |
|-----------|--------|-----|
| **Language** | Python 3.12 + FastAPI | Best AI/ML ecosystem, async-native |
| **Task Orchestration** | Temporal | Durable workflows, built-in retry, visibility |
| **Document Parsing** | Unstructured.io + LlamaParse fallback | Layout-aware, RAG-optimized |
| **OCR** | Tesseract (default) + Textract (premium) | Cost-tiered accuracy |
| **Chunking** | Structure-aware + contextual headers | Best retrieval quality |
| **Embeddings** | Voyage AI (default), per-tenant configurable | Top domain-specific benchmarks |
| **Vector Database** | Qdrant (clustered) | Multi-tenancy, hybrid search, performance |
| **BM25 Search** | OpenSearch (managed) | Scale, maturity, per-tenant indexes |
| **Metadata Database** | PostgreSQL 16 | ACID, JSONB, schema isolation |
| **Cache** | Redis 7 (Cluster) | Rate limiting, quotas, config cache, session |
| **Message Queue** | Apache Kafka | Durable, replayable, cost tracking events |
| **Object Storage** | S3 / MinIO | Raw docs, parsed text, chunks |
| **Container Orchestration** | Kubernetes (EKS/GKE) | Auto-scaling, KEDA, Helm |
| **Observability** | OpenTelemetry + Prometheus + Grafana | Industry standard, unified |
| **RBAC** | Casbin + PostgreSQL | Lightweight, multi-tenant native |
| **Auth** | API Keys + JWT (dual) | Server-to-server + user-facing |
| **CI/CD** | GitHub Actions + ArgoCD | Build/test + GitOps deployment |
| **IaC** | Terraform | Reproducible infrastructure |
| **Secrets** | HashiCorp Vault / AWS Secrets Manager | Secure credential management |

---

## Implementation Order

### Phase 1: Foundation (Week 1-2)
1. Project setup (FastAPI, Docker Compose, PostgreSQL, Redis)
2. Tenant context middleware + API key auth
3. PostgreSQL schema (tenants, documents, api_keys, configs)
4. Tenant config service with Pydantic models
5. Basic RBAC with Casbin

### Phase 2: Ingestion Pipeline (Week 2-4)
6. S3 upload + document metadata storage
7. Unstructured.io document parser integration
8. Structure-aware chunking with contextual headers
9. Embedding service abstraction (Voyage AI + fallback)
10. Qdrant integration (collection-per-tenant, upsert, search)
11. Temporal workflow: parse -> chunk -> embed -> index
12. Retry/DLQ + idempotency (content hash, workflow ID, upsert)

### Phase 3: Query Pipeline (Week 4-6)
13. Hybrid retrieval: Qdrant vector search + OpenSearch BM25
14. RRF fusion
15. Re-ranking with BGE-reranker
16. Context window optimization
17. LLM generation with citation support
18. Conversation memory (entity store + summary + sliding window)
19. Adaptive query rewriting

### Phase 4: Scale & Operations (Week 6-8)
20. Rate limiting + quota enforcement
21. Cost tracking (Kafka events + aggregation)
22. Circuit breakers for external services
23. Streaming responses (SSE)
24. Semantic caching layer
25. OpenTelemetry instrumentation
26. Kubernetes deployment configs + KEDA auto-scaling

### Phase 5: Polish (Week 8-10)
27. Admin dashboard (tenant management, usage metrics)
28. Document versioning (blue-green)
29. Incremental re-indexing
30. End-to-end tests + load tests
31. Architecture diagrams + design tradeoff document
32. Deploy to cloud

---

## Verification Plan

1. **Unit tests:** Each service (chunking, embedding, retrieval, generation) tested in isolation
2. **Integration tests:** Full ingestion pipeline (upload -> searchable), full query pipeline (question -> cited answer)
3. **Multi-tenancy tests:** Verify tenant A cannot access tenant B's data (intentional cross-tenant queries return empty)
4. **Load tests:** k6 or locust simulating 50K docs/hour ingestion + 100K queries/day
5. **Failure tests:** Kill embedding provider -> verify circuit breaker + BM25 fallback. Kill vector DB -> verify degraded mode. LLM timeout -> verify fallback model.
6. **Manual smoke test:** Upload a real PDF, ask questions, verify citations point to correct pages/sections
