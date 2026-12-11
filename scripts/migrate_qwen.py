"""Stage and verify a Qwen knowledge collection and backfill Sage via the local proxy.

Run on the Compose host. No source text, credentials or vectors go to stdout.
See docs/qwen-embeddings.md for sequencing, verification and rollback.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

MODEL = "qwen-embed-text"
TARGET = "enclave_knowledge_qwen"
TABLES = ("messages", "passages", "summaries")


def batches(items, size=8):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def embed(texts):
    import math
    import store

    if store.EMBEDDING_PROVIDER != "tinfoil" or store.EMBEDDING_MODEL != MODEL:
        raise RuntimeError("Expected the Tinfoil Qwen embedding configuration")
    vectors = store.embed_texts(texts)
    if len(vectors) != len(texts) or any(
        len(v) != 1024 or not all(map(math.isfinite, v)) or not any(v) for v in vectors
    ):
        raise ValueError("Incomplete or invalid Qwen response")
    return vectors


def documents(stage):
    import content_artifacts
    import database
    import store
    from qdrant_client import models

    client = store.get_qdrant_client()
    rows = database.get_connection().execute("""
        SELECT r.chunk_id, r.job_id, r.encrypted_text FROM retrieval_chunks r
        JOIN ingest_jobs j ON j.job_id = r.job_id
        WHERE j.is_current = 1 AND j.status = 'completed' ORDER BY r.chunk_id
    """).fetchall()
    chunks = {r["chunk_id"]: r for r in rows}

    def scan(name):
        points = {}
        offset = None
        while True:
            page, offset = client.scroll(name, limit=128, offset=offset, with_payload=True,
                                         with_vectors=False)
            for point in page:
                payload = point.payload
                key = payload["chunk_id"]
                if key in points or key not in chunks or chunks[key]["job_id"] != payload["job_id"]:
                    raise ValueError("Unexpected document or duplicate chunk in index")
                if any(field in payload for field in ("text", "fact_text", "source_text")):
                    raise ValueError("Expected minimized document payloads")
                points[key] = point
            if offset is None:
                break
        if points.keys() != chunks.keys():
            raise ValueError("Active SQLite chunks and Qdrant points differ")
        return points

    source = scan("enclave_knowledge")
    if stage:
        if store.COLLECTION_NAME == TARGET or client.collection_exists(TARGET):
            raise RuntimeError("Refusing to overwrite an existing or active collection")
        client.create_collection(TARGET, vectors_config=models.VectorParams(
            size=1024, distance=models.Distance.COSINE))
        for group in batches(rows):
            texts = ["passage: " + content_artifacts.decrypt_bytes(
                row["encrypted_text"].encode()).decode() for row in group]
            vectors = embed(texts)
            points = []
            for row, vector in zip(group, vectors, strict=True):
                old = source[row["chunk_id"]]
                points.append(models.PointStruct(
                    id=old.id, vector=vector,
                    payload={**old.payload, "embedding_model": MODEL, "embedding_provider": "tinfoil"},
                ))
            client.upsert(TARGET, points=points, wait=True)

    target = scan(TARGET)
    if client.get_collection(TARGET).config.params.vectors.size != 1024:
        raise ValueError("Wrong target dimension")
    digest = hashlib.sha256()
    for key, row in chunks.items():
        old, new = source[key], target[key]
        if new.id != old.id or new.payload != {
            **old.payload, "embedding_model": MODEL, "embedding_provider": "tinfoil"
        }:
            raise ValueError("Point identity or metadata mismatch")
        digest.update(json.dumps([key, row["encrypted_text"], new.id, new.payload],
                                 sort_keys=True).encode())
    return {"documents": len({r["job_id"] for r in rows}), "chunks": len(rows),
            "digest": digest.hexdigest()}


def run(args, data):
    result = subprocess.run(args, input=data, capture_output=True, text=True)
    if result.returncode:
        # Provider errors and SQL diagnostics can contain sensitive inputs.
        raise RuntimeError(f"{args[3]} operation failed (exit {result.returncode})")
    return result.stdout


def backend(container, action, data=None):
    code = Path(__file__).read_text()
    args = ["docker", "exec", "-i", container, "env", "EMBEDDING_MODEL=" + MODEL,
            "python", "-B", "-c", code, action]
    return json.loads(run(args, json.dumps(data)))


def sql(container, statement):
    return run(["docker", "exec", "-i", container, "sh", "-c",
                'exec psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
               statement)


def memory_rows(container):
    query = " UNION ALL ".join(
        f"SELECT '{table}' AS kind, id, content FROM {table}" for table in TABLES)
    raw = sql(container, f"SELECT row_to_json(r) FROM ({query}) r ORDER BY kind, id;")
    return [json.loads(line) for line in raw.splitlines()]


def prepare_memory(args):
    rows = memory_rows(args.postgres)
    digest = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    vectors = backend(args.backend, "_vectors", [row["content"] for row in rows])
    records = [(row["kind"], row["id"], vec) for row, vec in zip(rows, vectors, strict=True)]
    with open(args.cache, "x", encoding="utf-8") as f:
        json.dump({"digest": digest, "records": records}, f)
    return {"memory": len(rows)}


def apply_memory(container, cache):
    rows = memory_rows(container)
    data = json.loads(Path(cache).read_text())
    if data["digest"] != hashlib.sha256(json.dumps(rows).encode()).hexdigest():
        raise ValueError("Memory changed since staging. Regenerate the backfill.")
    lines = ["BEGIN;", "LOCK TABLE messages, passages, summaries IN SHARE ROW EXCLUSIVE MODE;",
             "CREATE TEMP TABLE backfill(kind text, id uuid, vec vector(1024), PRIMARY KEY(kind,id)) ON COMMIT DROP;",
             "COPY backfill FROM STDIN;"]
    for (kind, key, vector), row in zip(data["records"], rows, strict=True):
        if (kind, key) != (row["kind"], row["id"]) or kind not in TABLES:
            raise ValueError("Memory identity mismatch")
        lines.append(f"{kind}\t{uuid.UUID(key)}\t{json.dumps(vector, allow_nan=False)}")
    lines.append(r"\.")
    for table in TABLES:
        lines.extend([
            f"UPDATE {table} t SET embedding=b.vec FROM backfill b WHERE b.kind='{table}' AND b.id=t.id;",
            f"DO $$ BEGIN IF EXISTS (SELECT FROM {table} WHERE embedding IS NULL OR vector_dims(embedding) <> 1024) "
            "THEN RAISE EXCEPTION 'Incomplete backfill'; END IF; END $$;",
            f"REINDEX INDEX idx_{table}_embedding;",
        ])
    sql(container, "\n".join(lines + ["COMMIT;"]))
    return {"memory": len(rows)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["stage-documents", "verify-documents", "stage-memory",
                                          "apply-memory", "_stage", "_verify", "_vectors"])
    parser.add_argument("--backend", default="enclave-core-backend")
    parser.add_argument("--postgres", default="enclave-sage-postgres")
    parser.add_argument("--cache", default="qwen-memory.json")
    args = parser.parse_args()
    if args.action == "_vectors":
        result = [v for batch in batches(json.load(sys.stdin)) for v in embed(batch)]
    elif args.action in ("_stage", "_verify"):
        result = documents(args.action == "_stage")
    elif args.action == "stage-memory":
        result = prepare_memory(args)
    elif args.action == "apply-memory":
        result = apply_memory(args.postgres, args.cache)
    else:
        result = backend(args.backend, "_stage" if args.action == "stage-documents" else "_verify")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
