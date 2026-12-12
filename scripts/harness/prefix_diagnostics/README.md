# Offline request-prefix diagnostics

Compare two captured requests from a Dara conversation to locate the first change in their model inputs. The comparison uses local standard input and writes the result to standard output. It makes no model requests. To measure cache hits, inspect the usage actually reported by the provider.

Run with Node.js 24 from the repository root. For the synthetic controls, pipe an empty JSON array to the command.

```sh
echo '[]' | node scripts/harness/prefix_diagnostics/compare.mjs
```

For your own captures, pass a JSON array of objects. Each object has an `id`, a `current` capture and an optional `baseline` capture. Each capture contains string identifiers `callId`, `providerId`, `modelId`, `apiId`, `scope`, `actor`, `conversation`, `task` and `runnerAttempt`, integer `captureEpoch`, numeric HTTP `status` and the serialized JSON request in `requestJson`. The tested API IDs are `openai-completions` and `openai-responses`. Use stable, nonsecret identifiers when preparing captures. The output gives synthetic control results and one comparison per submitted pair.

The default comparison stops at task boundaries. For an explicit comparison across tasks in the same conversation, set `mode` to `cross_task_same_conversation`. Changes to the owner or conversation still prevent comparison. Missing capture identity or changing `prompt_cache_options` returns an inconclusive result. A matching structural prefix cannot establish how an upstream provider prices or caches that request.

The implementation in `upstream/` is sourced from MiniMax Code at commit `8928e540d8533886f13cb78687616591cc50fe4c`. Its MIT license and upstream notice accompany the file. Dara adds task, owner, resume and request-policy checks in the caller. [Upstream source](https://github.com/MiniMax-AI/minimax-code/blob/8928e540d8533886f13cb78687616591cc50fe4c/packages/local-runtime-v2/src/service/llm-context-inspector/prefix-comparator.ts)

The comparator and [MIT license](upstream/LICENSE) are unchanged. The [notice](upstream/NOTICE) points to the local license and the original project-wide declarations at that revision.
