from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_source_hash(files: list[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hash across sorted normalized project files.

    Matches WebX-Studio/backend/build-service/app/models.py byte-for-byte.
    """
    canonical = [
        {
            "path": str(item.get("path", "")).strip(),
            "content_hash": hashlib.sha256(
                str(item.get("content", "")).encode("utf-8")
            ).hexdigest(),
        }
        for item in sorted(files, key=lambda entry: str(entry.get("path", "")).strip())
    ]
    blob = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class RunCheckpointStore:
    """Durable per-run JSON checkpoint store.

    Preserves completed stages, generated candidate files, verification output,
    repair history, and rate-limit pause state so resuming after a Gemini quota
    reset or bounded repair stop never discards previously generated API output.
    """

    def __init__(self, checkpoint_dir: Path) -> None:
        self.checkpoint_dir = checkpoint_dir
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, run_id: str) -> Path:
        safe_id = "".join(ch for ch in run_id if ch.isalnum() or ch in {"-", "_"})
        if not safe_id:
            raise ValueError("Invalid run_id for checkpoint")
        return self.checkpoint_dir / f"{safe_id}.json"

    def load(self, run_id: str) -> dict[str, Any] | None:
        path = self.path_for(run_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def save(self, run_id: str, data: dict[str, Any]) -> Path:
        path = self.path_for(run_id)
        payload = {
            **data,
            "run_id": run_id,
            "updated_at": utc_now(),
        }
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp_path.replace(path)
        return path

    def initialize(
        self,
        run_id: str,
        project_id: str,
        prompt: str,
        stack: str,
    ) -> dict[str, Any]:
        existing = self.load(run_id)
        if existing is not None:
            return existing
        now = utc_now()
        manifest: dict[str, Any] = {
            "run_id": run_id,
            "project_id": project_id,
            "prompt": prompt,
            "stack": stack,
            "status": "queued",
            "completed_stages": [],
            "resume_from": "supervisor",
            "source_hash": "",
            "candidate_file_count": 0,
            "candidate": [],
            "plan": None,
            "supervisor_summary": "",
            "clarifying_questions": [],
            "verification": {},
            "quality_review": {},
            "repair_count": 0,
            "repair_history": [],
            "last_model_provider": "",
            "last_model_name": "",
            "pause_reason": "",
            "created_at": now,
            "updated_at": now,
        }
        self.save(run_id, manifest)
        return manifest

    def record_stage(
        self,
        run_id: str,
        stage: str,
        status: str,
        *,
        resume_from: str | None = None,
        updates: dict[str, Any] | None = None,
        model_provider: str = "",
        model_name: str = "",
        pause_reason: str = "",
    ) -> dict[str, Any]:
        manifest = self.load(run_id) or {
            "run_id": run_id,
            "completed_stages": [],
            "repair_history": [],
            "created_at": utc_now(),
        }
        completed = list(manifest.get("completed_stages") or [])
        if stage and stage not in completed:
            completed.append(stage)
        manifest["completed_stages"] = completed
        manifest["status"] = status
        if resume_from is not None:
            manifest["resume_from"] = resume_from
        if model_provider:
            manifest["last_model_provider"] = model_provider
        if model_name:
            manifest["last_model_name"] = model_name
        manifest["pause_reason"] = pause_reason
        if updates:
            for key, value in updates.items():
                manifest[key] = value
            if "candidate" in updates and isinstance(updates["candidate"], list):
                candidate = updates["candidate"]
                manifest["candidate_file_count"] = len(candidate)
                manifest["source_hash"] = compute_source_hash(candidate) if candidate else ""
        self.save(run_id, manifest)
        return manifest

    def record_repair_attempt(
        self,
        run_id: str,
        attempt: int,
        error_signature: str,
        source_hash: str,
        changed_paths: list[str],
        outcome: str,
    ) -> dict[str, Any]:
        manifest = self.load(run_id) or {
            "run_id": run_id,
            "completed_stages": [],
            "repair_history": [],
            "created_at": utc_now(),
        }
        history = list(manifest.get("repair_history") or [])
        history.append(
            {
                "attempt": attempt,
                "error_signature": error_signature,
                "source_hash": source_hash,
                "changed_paths": changed_paths,
                "outcome": outcome,
                "timestamp": utc_now(),
            }
        )
        manifest["repair_history"] = history[-20:]
        manifest["repair_count"] = attempt
        self.save(run_id, manifest)
        return manifest

    def summary(self, run_id: str) -> dict[str, Any] | None:
        manifest = self.load(run_id)
        if manifest is None:
            return None
        return {
            "run_id": manifest.get("run_id", run_id),
            "project_id": manifest.get("project_id", ""),
            "status": manifest.get("status", ""),
            "completed_stages": manifest.get("completed_stages", []),
            "resume_from": manifest.get("resume_from", ""),
            "source_hash": manifest.get("source_hash", ""),
            "candidate_file_count": manifest.get("candidate_file_count", 0),
            "repair_count": manifest.get("repair_count", 0),
            "repair_history": manifest.get("repair_history", []),
            "last_model_provider": manifest.get("last_model_provider", ""),
            "last_model_name": manifest.get("last_model_name", ""),
            "pause_reason": manifest.get("pause_reason", ""),
            "created_at": manifest.get("created_at", ""),
            "updated_at": manifest.get("updated_at", ""),
        }

    def delete(self, run_id: str) -> None:
        path = self.path_for(run_id)
        if path.exists():
            path.unlink()
