---
title: "Memory"
---

**Cross-task memory is disabled.** The CDK stack leaves `MEMORY_ID` unset for the orchestrator, AgentCore runtime, and ECS tasks. The orchestrator also omits `memory_id` from task payloads. Tasks with or without a repository skip memory reads, agent writes, and the orchestrator's fallback write.

The stack keeps the AgentCore Memory resource, existing records, and access grants. Deploy the updated stack for the change to take effect. The harness no longer extracts `## Agent notes` from pull request descriptions.

- **Use this doc for:** understanding what memory stores, how it flows through the pipeline, the security threat model, and the tiered implementation plan.
- **Related docs:** [SECURITY.md](/sample-autonomous-cloud-coding-agents/architecture/security) for prompt injection and memory poisoning mitigations, [EVALUATION.md](/sample-autonomous-cloud-coding-agents/architecture/evaluation) for how memory quality is measured, [ORCHESTRATOR.md](/sample-autonomous-cloud-coding-agents/architecture/orchestrator) for context hydration.

## Design principles

- **Fail-open** - Memory failures never block task execution, PR creation, or finalization. Memory is enrichment, not a prerequisite.
- **Repo-scoped** - All memory is namespaced per repository. Cross-repo knowledge sharing is opt-in, not default.
- **Lightweight writes** - Memory writes happen at task end and must not delay finalization.
- **Swappable backend** - The core uses a `MemoryStore` interface so implementations can be swapped (AgentCore Memory today; DynamoDB, vector store, or others later).

## What the repo already provides

Before designing external memory, recognize that the repository itself is a rich memory source:

| Source | What it provides |
|---|---|
| `CLAUDE.md` / `AGENTS.md` / `.cursor/rules/` | Team-maintained instructions for AI agents |
| Code, tests, CI config | Architecture, patterns, conventions, build pipeline |
| README, CONTRIBUTING.md | Setup, workflow, standards |
| Past PR descriptions and commit messages | How changes are documented |

External memory should provide what the repo cannot tell the agent.

## What external memory fills

| Category | Question it answers | Example |
|---|---|---|
| Execution history | "What happened last time?" | Agent tried approach X on this repo and the PR was rejected |
| Review feedback | "What did the reviewer say?" | "@alice always requests explicit TypeScript types, never `any`" |
| Operational learnings | "What breaks the build?" | "CI times out if >3 integration test files run in parallel" |
| User preferences | "How does this user want things done?" | "@bob prefers small atomic PRs; @carol prefers comprehensive ones" |
| Cross-task patterns | "What works for this repo?" | "API changes always require updating the OpenAPI spec" |

## Memory lifecycle

The original design has four phases. The diagram includes the planned feedback loop.

```mermaid
flowchart LR
    A[Load] -->|task start| B[Work]
    B -->|task end| C[Write]
    C -->|async| D[Feedback loop]
    D -->|next task| A
```

### Phase 1: Load (context hydration)

With an explicit memory ID, the orchestrator can load external memory via two parallel `RetrieveMemoryRecordsCommand` calls (semantic + episodic, 5-second timeout). The orchestrator trims results to a token budget. The harness ignores the resulting `memory_context` when building prompts. The budget is 2,000 tokens unless the repository's `RepoConfig` record holds a `memory_token_budget`, which a Blueprint sets with `agent.memoryTokenBudget` (see [Repository onboarding](/sample-autonomous-cloud-coding-agents/architecture/repo-onboarding#platform-defaults)).

| Retrieval | Strategy | Namespace | What it returns |
|---|---|---|---|
| Repository knowledge | Semantic search | `/{repo}/knowledge/` | Codebase patterns and conventions relevant to the task description |
| Past task episodes | Episodic search | `/{repo}/episodes/` | Summaries of similar past tasks on this repo |
| Review-derived rules | Custom (planned) | `/{repo}/review-rules/` | Persistent rules extracted from PR reviews |
| User preferences | User preference (planned) | `users/{username}` | Per-user execution preferences |

### Phase 2: Work (agent execution)

The agent works from the current task, its attachments, and any repository context.

### Phase 3: Write (task end)

With an explicit memory ID, the agent can still write a task episode containing the outcome, PR URL, duration, and cost. If the agent did not write an episode, an orchestrator configured with a memory ID can write a minimal one. Neither path extracts repository knowledge from PR descriptions.

### Phase 4: Feedback loop (async)

The proposed feedback loop would use GitHub webhooks.

- **PR review events** - Extract actionable rules via LLM, write to review feedback memory
- **PR close/merge events** - Record outcome signal (positive/negative) on the task episode

For the new pull requests that the hourly read of GitHub follows, the merge or close itself is already on the task record, and in the task's events as `pr_outcome_recorded` (see [Pull-request outcomes](/sample-autonomous-cloud-coding-agents/architecture/observability#pull-request-outcomes) in OBSERVABILITY.md).

## Memory components

### Short-term memory

The agent can use the conversation and tool results within its current session while cross-task memory is disabled.

### Long-term memory

AgentCore Memory retains stored records under its existing retention policy. The deployed task pipeline skips retrieval and storage.

### Code attribution

The `Task-Id` trailer links each agent commit to its task. Use that ID to look up the prompt version in the [task replay bundle](/sample-autonomous-cloud-coding-agents/architecture/observability#task-replay-bundle).

### Review feedback memory

This component is planned.

**How it works:** A GitHub webhook fires on PR review events. A Lambda fetches the comments, calls Bedrock to extract generalizable rules (not one-off corrections), and writes them to memory namespaced per repository. At task start, these rules are retrieved and injected into the prompt.

**Design considerations:**

- **Reviewer authority** - Maintainer feedback should carry more weight than contributor feedback
- **Rule expiry** - Rules not relevant in N tasks may be stale. Consider TTL or relevance checks.
- **Extraction quality** - The LLM prompt that extracts rules is critical. Vague extraction produces vague rules that match poorly on retrieval.
- **Security** - PR review comments are attacker-controlled input. See [SECURITY.md](/sample-autonomous-cloud-coding-agents/architecture/security).

### User preference memory

Per-user preferences extracted from task descriptions (explicit) and review patterns (implicit). Lower priority than repo knowledge and review feedback.

## AgentCore strategy mapping

| Component | Strategy | Namespace | Read | Write |
|---|---|---|---|---|
| Repo knowledge | Semantic (`SemanticKnowledge`) | `/{actorId}/knowledge/` | Disabled | Removed |
| Task episodes | Episodic (`TaskEpisodes`) | `/{actorId}/episodes/{sessionId}/` | Disabled | Disabled |
| Review feedback | Custom (planned) | `/{actorId}/review-rules/` | Task start | PR review webhook |
| User preferences | User preference (planned) | `users/{username}` | Task start | Extracted from patterns |

Namespace conventions:
- `{actorId}` and `{sessionId}` are the only valid AgentCore template variables. Templates are set on extraction strategies at resource creation.
- The actor ID is `owner/repo` for tasks with a repository and `user:{user_id}` for tasks without one. `sessionId = taskId` for episodic partitioning.
- Changing namespace templates requires recreating the Memory resource (breaking infrastructure change).
- Reads use the `namespacePath` field on [`RetrieveMemoryRecords`](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_RetrieveMemoryRecords.html) for hierarchical retrieval — episodic records live one level below the parent path so a hierarchical query is required to surface them.

## Memory consolidation

Over time, memory accumulates contradictory records (e.g. "team uses Jest" from task #10, "team migrated to Vitest" from task #25). Without resolution, the agent receives conflicting guidance.

**Strategy:**
- **Favor recency** as baseline. Newer records supersede older contradictory records within the same scope.
- **Scope-aware** - Contradictions within the same module favor recency. Contradictions across scopes coexist (both may be correct).
- **Explicit supersession** for review rules - When a new rule contradicts an existing one, mark the old as superseded.
- **Episodic reflection** - After every N tasks on a repo, AgentCore's episodic reflection generates higher-order patterns from episodes.

## Error handling

| Failure | Severity | Behavior |
|---|---|---|
| Memory load fails at task start | Non-fatal | Agent proceeds with repo-intrinsic knowledge only. Warning logged. |
| Memory write fails at task end | Retry | Exponential backoff (3 attempts). If still failing, log and proceed. Learnings are lost but task outcome is unaffected. |
| Feedback extraction Lambda fails | Retry | GitHub webhook delivery retries. Manual re-processing via `start_memory_extraction_job`. |
| Empty results (new repo) | Expected | First 5-10 tasks will have sparse memory. Agent falls back to code exploration. Normal cold-start behavior. |

## Tiered implementation

Memory components are validated incrementally. Each tier must demonstrate measurable improvement before proceeding.

| Tier | Components | Status | What it tests |
|---|---|---|---|
| 0 | No external memory (baseline) | Complete | Control group: repo-intrinsic context only |
| 1 | Repo knowledge + task episodes | **Disabled** | Does remembering across tasks improve work over time? |
| 2 | Review feedback loop | Planned | Does learning from PR reviews reduce revision cycles? |
| 3 | User preferences + episodic reflection | Planned | Do per-user prefs and cross-task patterns improve PR quality? |
| 4 | Structured knowledge graph | Speculative | Only if semantic search proves insufficient for specific query patterns |

## Security

The memory system is an attack surface. OWASP classifies memory poisoning as **ASI06** (2026 Top 10 for Agentic Applications), recognizing that persistent memory attacks are fundamentally different from single-session prompt injection: a single poisoned entry can affect all future tasks on a repository.

### Threat model

**Intentional attacks:**

| Vector | Entry point | Severity |
|---|---|---|
| Query-based injection (MINJA) | Task descriptions / issue content stored as legitimate memory | Critical |
| Indirect injection via tool outputs | GitHub issues, PR comments flowing through hydration into memory | Critical |
| Experience grafting | Manipulated task episodes inducing behavioral drift | High |
| Poisoned RAG retrieval | Content engineered to rank highly for specific queries | High |
| Review comment injection | Malicious PR comments extracted as persistent rules | High |

**Emergent corruption (no external attacker):**

| Pattern | Description | Severity |
|---|---|---|
| Hallucination crystallization | Agent hallucinates a fact and writes it as a learning. Future tasks retrieve and reinforce it. | High |
| Error feedback loops | Bad episode retrieved by similar task, error repeated, new bad episode amplifies mistake | High |
| Stale context | Without temporal decay, 6-month-old memories carry equal weight to yesterday's | Medium |
| Contradictory accumulation | Conflicting records degrade decision quality (see Memory consolidation) | Medium |

### Defense layers

No single layer is sufficient. The target architecture follows six layers:

```mermaid
flowchart TB
    A["1. Input moderation + trust scoring"] --> B["2. Provenance tagging + content hashing"]
    B --> C["3. Storage isolation + namespace scoping"]
    C --> D["4. Trust-scored retrieval + temporal decay"]
    D --> E["5. Write-ahead validation (guardian pattern)"]
    E --> F["6. Anomaly detection + circuit breakers"]
```

| Layer | Status | What it does |
|---|---|---|
| 1. Input moderation | **Implemented** | `sanitizeExternalContent()` strips HTML, injection patterns, control chars, bidi overrides. Content trust metadata tags each source. |
| 2. Provenance tagging | **Implemented** | Source type, SHA-256 hash, and schema version on every write. Hash is audit trail (AgentCore transforms content, so read-path sanitization is the real defense). |
| 3. Storage isolation | **Partial** | Per-repo namespace isolation. Token budget limits blast radius. Repo format validation prevents namespace confusion. |
| 4. Trust-scored retrieval | Open | Planned: temporal decay, source reliability weighting, threshold filtering |
| 5. Write-ahead validation | Open | Planned: separate model evaluates proposed memory updates before commit |
| 6. Anomaly detection | Open | Planned: write pattern monitoring, behavioral drift detection, automatic halt |

See [GitHub issues](https://github.com/aws-samples/sample-autonomous-cloud-coding-agents/issues) for the phased implementation plan and [SECURITY.md](/sample-autonomous-cloud-coding-agents/architecture/security) for the broader security context.
