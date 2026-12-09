# KubeChain V1 Known Limitations

1. **Anvil Is a Development Node, Not a Production Ethereum Client**:
   - Anvil does not implement DevP2P gossip or Proof-of-Stake consensus (Engine API). Multiple Anvil replicas do not share state or synchronize blocks with each other.
   - `SyncMonitor` intentionally disables `eth_syncing` and cross-node block-lag comparisons for `ClientType.ANVIL`.
2. **Zero Automatic Retries on `eth_sendRawTransaction`**:
   - Per [ADR-003](decisions/ADR-003-rpc-caching-retry-semantics.md), transaction broadcasts are never retried automatically to prevent duplicate submissions or nonce collisions. Clients must handle resubmission.
3. **In-Memory API Key Store Reloading**:
   - `APIKeyStore` supports runtime rotation (`rotate_key`) and revocation (`revoke_key`), but environment-backed keys (`AUTH_API_KEY_HASHES` from Kubernetes Secrets) require a pod rollout or future dynamic Secret watcher to reload without restart.
4. **Live Cluster & Benchmark Measurements Pending**:
   - All in-process unit, integrated system, and E2E tests pass deterministically; live `kind`, `helm`, `k6`, and Chaos Mesh benchmarks remain pending host runtime execution.
5. **No Cloud / AWS EKS Provisioning in V1**:
   - Terraform and AWS EKS deployment are deferred to Phase 9 (`infra/terraform/`).
