# Upgrade a Tinfoil Nomic installation to Qwen

New installations default to `qwen-embed-text`. For an existing Nomic deployment,
use the following procedure with a compatible Sage build and pgvector 0.5+
(HNSW). Keep the Tinfoil proxy, API credentials and chat model unchanged.
The hosted embedding endpoint returns 1,024 dimensions. It rejects a requested
width of 768. The hosted input limit is 4K tokens. Check long messages and
summaries before the maintenance window.

## Prepare on the Compose host

1. Take a recoverable backup of SQLite, Postgres, the knowledge collection,
   configuration and the running images. Verify the restore on isolated storage.
2. Run from a private directory with Python 3.11+ and access to Docker.
   The script defaults to the Enclave container names. Use `--backend` and
   `--postgres` to override them. It embeds through the backend's existing
   Tinfoil proxy. It never needs the API key on the command line.
3. With the original backend still running, run
   `python3 /path/to/scripts/migrate_qwen.py stage-documents` and save the
   resulting counts and digest. This expects the original `enclave_knowledge`
   collection and minimized payloads matching active, completed SQLite chunks.
   It builds `enclave_knowledge_qwen` separately and copies point IDs and filters.
   A partial target is never overwritten. Inspect an interrupted rebuild and
   remove only the unused partial target before restarting.
4. Run `python3 /path/to/scripts/migrate_qwen.py stage-memory`. Keep the generated
   `qwen-memory.json` private. It contains vectors and row IDs. A failed embedding
   must be investigated before promotion. No text is truncated.

## Cut over

1. Put the site in maintenance and drain traffic. Run `verify-documents` with
   the same script and compare the digest to the staged result. If documents
   changed, rebuild the staging collection before switching. Stop writers.
2. Set `EMBEDDING_MODEL` and `TINFOIL_EMBEDDING_MODEL` to `qwen-embed-text`.
   Set `QDRANT_KNOWLEDGE_COLLECTION=enclave_knowledge_qwen` in the effective
   backend environment and in any future carryover process. Update the saved
   Admin embedding setting through the audited deployment configuration API.
3. Start the new Sage with the gateway offline. Its Diesel migration preserves
   Nomic vectors for rollback. Run `python3 /path/to/scripts/migrate_qwen.py apply-memory`
   from the private directory. The backfill checks source identity, updates all
   three tables in one transaction and rebuilds their indexes. If memory changed,
   stage a new cache using the stopped-traffic backend and retry.
4. Start the matching backend and gateway. Check the model and collection
   settings, row counts, 1,024-dimensional vectors, document access, ingests,
   multilingual search, conversation recall and chat. Reopen traffic once verified.
   Remove the private cache. Keep the original index and columns through the
   rollback window, then retire them according to the installation's retention policy.

## Roll back before reopening

Stop writers. Revert the latest Sage Diesel migration
(`20261211000001`), restore both images, the old environment and the saved
embedding setting, and verify that the original index and memory are active.
After new writes, reconcile changed records before rollback. A retired Nomic
endpoint cannot generate new queries even with a restored index.
