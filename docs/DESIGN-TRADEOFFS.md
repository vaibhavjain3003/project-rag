# Design Tradeoffs Document

This document summarizes every major architectural decision, the options considered, and why we chose what we did. Each section follows the format: **Decision -> Options -> What We Chose -> Why -> What We Gave Up**.

---

## 1. Language & Framework

| Option | Strengths | Weaknesses |
|--------|-----------|------------|
| **Python / FastAPI** | Best AI/ML library ecosystem, async-native, Pydantic validation, auto-generated OpenAPI docs | Slower CPU-bound performance, GIL limits true parallelism |
| Node / Express | Good async model, TypeScript, large npm ecosystem | Weak AI/ML library support, must call Python services |
| Go / Gin | Excellent performance, low memory, goroutines | Minimal AI/ML ecosystem, verbose, fewer AI engineers |

**Chose: Python / FastAPI**
**Why:** The AI/ML ecosystem advantage is decisive. Every embedding provider SDK, every LLM SDK, every document parser is Python-first. Our bottleneck is I/O (waiting for API calls, DB queries), not CPU -- so Python's speed disadvantage doesn't matter.
**Gave up:** Raw throughput. If we find CPU-bound bottlenecks, we'd write those specific components in Go (e.g., a high-throughput API gateway).

---

## 2. Task Orchestration

| Option | Throughput | Workflow Support | Retry/DLQ | Ops Complexity |
|--------|-----------|-----------------|-----------|---------------|
| **Temporal** | 10-50K tasks/sec | Native workflows-as-code | Built-in, configurable | Medium |
| BullMQ (Redis) | 10-50K msgs/sec | Manual chaining | Built-in | Low |
| Apache Kafka | Millions msgs/sec | None built-in | Manual | High |
| AWS SQS + Step Functions | ~3K msgs/sec | Native DAG | Built-in | Low (managed) |

**Chose: Temporal**
**Why:** Our ingestion pipeline is multi-step (parse -> metadata -> chunk -> embed -> index) where each step fails independently. Temporal treats this as durable code -- a crash mid-pipeline resumes from the last completed step, not from scratch. This eliminates massive boilerplate for state management, saga patterns, and partial failure recovery.
**Gave up:** Simplicity. Temporal requires running a server (or paying for Temporal Cloud). For teams wanting minimal ops, BullMQ is a viable fallback.

---

## 3. Document Parsing

| Option | Layout Awareness | Table Extraction | Format Coverage |
|--------|-----------------|-----------------|----------------|
| **Unstructured.io** | Excellent (typed elements: Title, NarrativeText, Table, ListItem) | Good | PDF, DOCX, HTML, images, email |
| Apache Tika | Basic (flattens structure) | Poor | 1000+ formats |
| LlamaParse | Excellent (AI-driven) | Best-in-class | Primarily PDFs |

**Chose: Unstructured.io primary, LlamaParse fallback for complex PDFs**
**Why:** For RAG, layout-aware parsing is critical. A heading like "Section 4: Liability" tells the chunker where topics change. Unstructured.io preserves document structure as typed elements, which directly enables our structure-aware chunking strategy. Tika flattens this.
**Gave up:** Tika's broader format coverage (1000+ formats vs Unstructured's ~10). We handle the common enterprise formats (PDF, DOCX, HTML, text); exotic formats would need custom parsers.

---

## 4. Chunking Strategy

| Option | Retrieval Quality | Speed | Cost |
|--------|------------------|-------|------|
| **Structure-aware + contextual headers** | Excellent | Fast | Low |
| Fixed-size (N tokens) | Poor (splits mid-sentence) | Fastest | Lowest |
| Recursive character | Moderate | Fast | Low |
| Semantic chunking (embedding-based) | Good | Slow (embedding per sentence) | High |

**Chose: Structure-aware chunking with contextual headers**
**Why:** Since Unstructured.io outputs typed elements, we use document structure (headings, sections, paragraphs) as natural chunk boundaries. Each chunk gets a contextual header like `[Document: MSA | Section: 4. Liability | Page: 7]`. This dramatically improves retrieval quality at near-zero cost, per Anthropic's "contextual retrieval" research.
**Gave up:** Semantic chunking's ability to detect topic shifts within unstructured text. Our approach depends on documents having some structure (headings, sections). For truly unstructured text (e.g., transcripts), we fall back to recursive character splitting.

---

## 5. Embedding Model

| Option | Quality (MTEB) | Cost/1M tokens | Dimensions | Data Residency |
|--------|---------------|----------------|------------|---------------|
| **Voyage AI voyage-3-large** | Top-3 domain-specific | ~$0.12 | 1024 | Cloud API |
| OpenAI text-embedding-3-large | Top-5 general | $0.13 (3072d), $0.02 (256d) | 3072 (truncable) | Cloud API |
| Cohere embed-v4 | Top-3 multilingual | ~$0.10 | 1024 | Cloud API |
| Self-hosted BGE-M3 | Top-10 | GPU infra only | 1024 | On-prem |

**Chose: Voyage AI as default, per-tenant configurable**
**Why:** For enterprise RAG in legal/finance/healthcare, Voyage AI leads domain-specific retrieval benchmarks. Its 32K token input handles larger chunks. But the critical decision: **embedding model is a per-tenant configuration**. Some tenants need data residency (self-hosted), others want cost optimization.
**Gave up:** Simplicity of a single model. Per-tenant models mean we must store the model identifier with each vector and never mix embeddings from different models in the same search.

---

## 6. Vector Database

| Option | Multi-Tenancy | Scale | Hybrid Search | Ops Complexity | Cost |
|--------|--------------|-------|--------------|---------------|------|
| **Qdrant** | Native collections | Billions | Sparse+dense | Medium (self-hosted) | Medium |
| pgvector | Manual (tenant_id) | ~5-10M vectors | Manual | Low (just Postgres) | Low |
| Pinecone | Namespaces | Auto-scales | Sparse+dense | None (managed) | High |
| Weaviate | Built-in multi-tenancy | Billions | Native BM25+vector | Medium | Medium |
| Milvus | Partitions | Billions (distributed) | Sparse+dense | High | Medium |

**Chose: Qdrant**
**Why:** At 10M+ docs per tenant (500M+ total vectors), pgvector won't scale. Qdrant's collection-per-tenant maps perfectly to our isolation model. Scalar quantization reduces memory 4x. Sparse+dense vector support enables hybrid search in a single query. Rust-based performance is consistently top-tier.
**Gave up:** pgvector's simplicity (just Postgres) and Pinecone's zero-ops managed experience. We now operate a Qdrant cluster. Also gave up Weaviate's built-in BM25, requiring a separate OpenSearch deployment.

---

## 7. BM25 Search Engine

| Option | Maturity | Scale | BM25 Quality | Ops Burden |
|--------|---------|-------|-------------|-----------|
| **OpenSearch (managed)** | High | Excellent | Full-featured | Medium (managed reduces) |
| Elasticsearch | Highest | Excellent | Full-featured | High (self-managed) |
| Vector DB built-in (Qdrant/Weaviate) | Medium | Good | Basic | Low |
| PostgreSQL full-text search | Low | Fair | Basic | Low |

**Chose: OpenSearch (managed)**
**Why:** At 10M+ docs with enterprise SLAs, a dedicated search engine is the safer bet. OpenSearch is truly open-source (Apache 2.0), and the AWS managed service removes JVM-tuning and cluster-management burden. Index-per-tenant provides isolation.
**Gave up:** Simplicity of using Qdrant's built-in sparse vectors for BM25. We're running a second data system (OpenSearch) alongside Qdrant. If Qdrant's BM25 matures, we could consolidate later.

---

## 8. Hybrid Fusion Strategy

| Option | Tuning Required | Robustness | Score Sensitivity |
|--------|----------------|-----------|------------------|
| **Reciprocal Rank Fusion (RRF)** | None (k=60) | High | Rank only |
| Weighted Linear Combination | Per-domain alpha | Medium | Full scores (needs normalization) |
| Learned Fusion | Training data | Variable | Full features |

**Chose: RRF as default, weighted linear as per-tenant override**
**Why:** RRF works well out of the box with zero tuning. Critical for a multi-tenant platform where you onboard tenants continuously and can't tune fusion weights for each one. Once enough query data exists, tenants can switch to weighted linear.
**Gave up:** Potential quality gains from learned fusion or tuned weights. But those require labeled data we won't have at launch.

---

## 9. Re-ranking Model

| Option | Accuracy | Latency | Cost | Privacy |
|--------|---------|---------|------|---------|
| **Self-hosted BGE-reranker-v2-m3** | High (within 2-3% of Cohere) | 50-150ms | GPU infra (fixed) | Full (data stays internal) |
| Cohere Rerank | Highest | 100-200ms | $1/1K queries | Low (data sent to Cohere) |
| ColBERT | Medium-High | 20-50ms | Storage + GPU | Full |
| LLM-as-Reranker | Highest | 1-3s | Very high | Varies |

**Chose: Self-hosted BGE-reranker as default, Cohere as premium add-on**
**Why:** Enterprise tenants in legal/healthcare/finance need data privacy. Sending document chunks to an external API may violate compliance requirements. Self-hosting ensures chunks never leave infrastructure. BGE-reranker benchmarks within 2-3% of Cohere.
**Gave up:** Cohere's slightly higher accuracy and zero-ops experience. For privacy-insensitive tenants, we offer Cohere as an add-on.

---

## 10. Tenant Isolation Strategy

| Option | Isolation Strength | Cost | Ops Complexity |
|--------|-------------------|------|---------------|
| Shared-everything (tenant_id column) | Weak (one missing WHERE = data leak) | Cheapest | Lowest |
| **Namespace-per-tenant** (schema/collection) | Strong logical | Moderate | Moderate |
| Database-per-tenant | Strongest (physical) | Most expensive | Highest |

**Chose: Hybrid tiered model**
- Standard tier: Namespace-per-tenant (shared infra, per-tenant schemas/collections)
- Enterprise tier: Dedicated instances
- Regulated tier: Full infrastructure isolation (separate VPC)

**Why:** One-size-fits-all doesn't work. A startup SaaS tenant doesn't need dedicated infrastructure, but a HIPAA-regulated hospital does. The tiered model matches isolation to compliance needs and willingness to pay.
**Gave up:** Simplicity. We now manage three isolation tiers with different provisioning, monitoring, and migration paths. But this is essential for serving legal/finance/healthcare.

---

## 11. LLM Selection Strategy

| Option | Capability | Latency | Cost |
|--------|-----------|---------|------|
| Single model for everything | Consistent | Varies | Suboptimal |
| **Multi-model routing** | Optimized per task | Optimized | Optimized |
| Self-hosted only (Llama) | Full privacy | Variable | GPU infra |

**Chose: Multi-model architecture with per-tenant preferences**
- Pipeline tasks (classification, rewriting): Claude Haiku 3.5 (fast, cheap)
- Default generation: Claude Sonnet 4 (balanced)
- Complex queries: Claude Opus 4 (maximum accuracy)
- Per-tenant override: configurable (Azure OpenAI, self-hosted, etc.)

**Why:** Using Opus for every query is wasteful. Query classification and rewriting don't need frontier reasoning. Routing by task complexity optimizes cost while maintaining quality where it matters.
**Gave up:** Simplicity. Multi-model routing adds complexity (routing logic, multiple API integrations, consistency across models). But at 100K+ queries/day, the cost savings are significant.

---

## 12. Conversation Memory

| Option | Token Cost | Info Retention | Scale |
|--------|-----------|---------------|-------|
| Full history | Unbounded | 100% | Poor |
| Sliding window (last N turns) | Bounded | Low for old turns | Good |
| Summary compression | Bounded | Medium | Good |
| **Hybrid (entity store + summary + window)** | Bounded | High | Best |

**Chose: Hybrid memory**
**Why:** Enterprise conversations are long (20+ turns). Legal teams may spend 30 minutes exploring a contract. Entity store captures key facts (current document, parties, clause numbers) for instant coreference resolution. Summary captures the arc. Sliding window keeps recent context.
**Gave up:** Implementation simplicity. Hybrid memory has three components to maintain and synchronize. Sliding window alone covers 80% of cases but loses critical context for the 20% of complex enterprise conversations.

---

## 13. Metadata Database

| Option | Consistency | Schema Flexibility | Tenant Isolation | Ecosystem |
|--------|-----------|-------------------|-----------------|-----------|
| **PostgreSQL 16** | ACID | JSONB + relational | Native schemas | Massive |
| MongoDB | Eventual (tunable) | Native document | Per-database | Large |
| DynamoDB | Strong (per-item) | Key-value / document | Partition-based | AWS only |

**Chose: PostgreSQL**
**Why:** ACID transactions matter for billing, access control, and audit logs. Schema-per-tenant isolation is native. JSONB handles semi-structured config. The ecosystem (ORMs, migration tools, monitoring) is unmatched. Everyone knows Postgres.
**Gave up:** MongoDB's schema flexibility (every doc can differ) and DynamoDB's zero-ops scaling. But JSONB covers the flexibility needs, and Postgres scales with read replicas.

---

## 14. Message Queue

| Option | Durability | Replay | Throughput | Ops Complexity |
|--------|-----------|--------|-----------|---------------|
| **Apache Kafka** | Excellent (replication) | Yes (offset replay) | Millions msgs/sec | High |
| RabbitMQ | Good | No (consume-and-delete) | Lower | Medium |
| AWS SQS | Good (managed) | No | Moderate | Low |
| Redis Streams | Moderate | Limited | High | Low |

**Chose: Kafka**
**Why:** Kafka's durability and replay capability are essential for cost tracking (billing data can never be lost) and audit logging. Partitioning maps naturally to per-tenant isolation. Consumer groups enable scaling workers independently.
**Gave up:** Simplicity. Kafka requires ZooKeeper/KRaft and broker tuning. For teams on AWS, SQS + SNS is simpler. Managed Kafka (Confluent Cloud) reduces the ops burden significantly.

---

## 15. Caching Strategy

| Option | Cache Hit Rate | Complexity | Risk |
|--------|---------------|-----------|------|
| Exact match (hash-based) | Very low (exact duplicates only) | Lowest | None |
| **Semantic cache (embedding similarity)** | High (catches paraphrases) | Medium | False positives if threshold too low |
| **Hierarchical (query + retrieval + LLM)** | Highest | Highest | Multi-layer invalidation complexity |

**Chose: Hierarchical cache with semantic query cache primary**
**Why:** At 100K+ daily queries, caching is essential. The semantic query cache (similarity > 0.95) catches paraphrases ("What is the SLA?" vs "Tell me about the SLA"). The retrieval cache saves the most expensive pipeline stages. The LLM response cache catches identical prompts.
**Gave up:** Simplicity. Three cache layers means three invalidation strategies. But the cost savings and latency improvements at scale justify the complexity.

---

## Cross-Cutting Tradeoffs

### Simplicity vs. Enterprise Requirements
We consistently chose more complex solutions (Temporal over BullMQ, Qdrant over pgvector, hybrid memory over sliding window). This is deliberate -- the problem statement demands enterprise-grade reliability, compliance, and scale. A simpler stack would be faster to build but would fail at 10M+ docs, HIPAA compliance, or 100K queries/day.

### Self-Hosted vs. Managed Services
We lean self-hosted for data-touching components (embedding, re-ranking, vector DB) and managed for infrastructure (OpenSearch, Kafka via Confluent). This gives privacy control where it matters and ops simplicity where it doesn't.

### Per-Tenant Configurability vs. Platform Simplicity
Many decisions are "per-tenant configurable" (embedding model, LLM, isolation tier, fusion weights). This adds code complexity but is essential for a multi-tenant platform serving diverse industries. A legal firm and a SaaS startup have fundamentally different needs.

### Cost Optimization vs. Quality
We use tiered approaches (Haiku for pipeline tasks, Sonnet for default, Opus for complex; Tesseract for default OCR, Textract for premium). This keeps costs manageable at scale while offering quality where it matters. The alternative (always use the best model) would be 5-10x more expensive.
