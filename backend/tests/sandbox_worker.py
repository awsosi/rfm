"""
A worker on a local sandbox folder, for PUSH and folder replace tests.

By default the commands are carried out here in Python. With

    TEST_WORKER_ADDR=host:port TEST_SANDBOX=/sandbox

they go to the worker's real C# code instead (``workers/TestDriver``), which
must run on the same folder: A, B and C below ``TEST_SANDBOX``.
"""

import asyncio
import base64
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from api.schemas import WorkerCommandResponse
from api.services.content_validation_service import matches_ignore_mask
from api.services.worker_service import WorkerCommunicationError, WorkerService

WORKER_ADDR = os.getenv("TEST_WORKER_ADDR")


class SandboxWorkerService(WorkerService):
    def __init__(self, settings, root: Path):
        super().__init__(settings)
        self.root = Path(root)
        for letter in "ABC":
            shutil.rmtree(self.root / letter, ignore_errors=True)
            (self.root / letter).mkdir(parents=True, exist_ok=True)
        self.commands = []
        self.unknown = set()  # commands an older worker does not have
        self.before = None  # callable(command) run first; raise to inject a failure
        self.after = None  # callable(command) run after success; raise to lose the answer

    def path(self, virtual: str) -> Path:
        return self.root / virtual[0].upper() / virtual[2:].strip("/")

    def tree(self, virtual: str) -> dict:
        """{relative path: bytes} of everything below a folder."""
        base = self.path(virtual)
        return {str(p.relative_to(base)): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}

    def write(self, virtual: str, content: bytes = b"old") -> None:
        target = self.path(virtual)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    async def send_command(self, worker, command, db, operation_id=None):
        self.commands.append(command.command)
        if command.command in self.unknown:
            raise WorkerCommunicationError(f"Worker TEST command failed: Unknown command: {command.command}")
        if self.before:
            self.before(command)
        if WORKER_ADDR:
            answer = await self._remote(command)
        else:
            try:
                answer = {"status": "success", "error_details": getattr(self, f"_{command.command}")(command)}
            except (OSError, ValueError) as exc:
                answer = {"status": "failed", "message": str(exc)}
        if answer["status"] != "success":
            raise WorkerCommunicationError(f"Worker TEST command failed: Worker command failed: {answer['message']}")
        if self.after:
            self.after(command)
        details = answer.get("error_details") or {}
        return WorkerCommandResponse(
            status="success", message="ok",
            file_count=answer.get("file_count", details.get("file_count")),
            total_size_bytes=answer.get("total_size_bytes"),
            error_details={"error_details": details},
        )

    async def _remote(self, command) -> dict:
        host, port = WORKER_ADDR.split(":")
        reader, writer = await asyncio.open_connection(host, int(port), limit=1 << 28)
        writer.write(json.dumps({
            "command_id": 1, "command": command.command, "source_path": command.source_path,
            "dest_path": command.dest_path, "parameters": command.params or {},
        }).encode() + b"\n")
        line = await reader.readline()
        writer.close()
        return json.loads(line)

    # -- the same commands in Python ---------------------------------------
    def _folder(self, virtual: str) -> Path:
        folder = self.path(virtual)
        if not folder.is_dir():
            raise FileNotFoundError(f"Directory not found: {folder}")
        return folder

    def _virtual(self, path: Path) -> str:
        letter, *rest = path.relative_to(self.root).parts
        return f"{letter}:/" + "/".join(rest)

    def _list(self, command):
        folder = self._folder(command.params["path"])
        found = folder.rglob("*") if command.params.get("recursive") else folder.iterdir()
        return {"items": [
            {"path": self._virtual(p), "name": p.name, "size": p.stat().st_size if p.is_file() else 0,
             "modified": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(),
             "type": "directory" if p.is_dir() else "file", "is_directory": p.is_dir()}
            for p in sorted(found)
        ]}

    def _validate_dir(self, command):
        folder = self._folder(command.source_path)
        files = sorted(p.name for p in folder.iterdir() if p.is_file())
        allowed = command.params["allowed_extensions"]
        non_image = [n for n in files if n.rpartition(".")[2].lower() not in allowed]
        return {"files": files, "total_files": len(files), "image_count": len(files) - len(non_image),
                "non_image_files": non_image, "invalid_files": [],
                "subdirectory_count": sum(p.is_dir() for p in folder.iterdir())}

    def _copy(self, command):
        source, target, params = self._folder(command.source_path), self.path(command.dest_path), command.params or {}
        names = params.get("only_files")
        if names is None:
            names = [str(p.relative_to(source)) for p in (source.iterdir() if params.get("flatten") else source.rglob("*"))
                     if p.is_file() and not matches_ignore_mask(p.name, params.get("ignore_masks") or [])]
        missing = [n for n in names if not (source / n).is_file()]
        if missing:
            raise FileNotFoundError(f"Files missing in the source: {', '.join(missing)}")
        for name in names:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target / name)
        return {"file_count": len(names)}

    def _move(self, command):
        source, target = self.path(command.source_path), self.path(command.dest_path)
        if not source.exists():
            raise FileNotFoundError(f"Source not found: {source}")
        if target.exists():
            raise FileExistsError(f"Cannot create a file when that file already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        return {}

    def _delete(self, command):
        path = self.path(command.source_path)
        if not path.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        return {}

    def _remove_files(self, command):
        folder, masks = self._folder(command.source_path), command.params.get("ignore_masks") or []
        for name in command.params["files"]:
            (folder / name).unlink(missing_ok=True)
        if all(p.is_file() and matches_ignore_mask(p.name, masks) for p in folder.iterdir()):
            shutil.rmtree(folder)
        return {"file_count": len(command.params["files"])}

    def _find_dir(self, command):
        params, level, matches = command.params, [self._folder(command.source_path)], []
        for _ in range(params["max_depth"]):
            level = [d for folder in level for d in sorted(folder.iterdir())
                     if d.is_dir() and self._virtual(d) not in params["exclude"]]
            matches += [self._virtual(d) for d in level if d.name.lower() == params["name"].lower()]
        return {"matches": matches}

    def _swap_dir(self, command):
        source, target = self._folder(command.source_path), self._folder(command.dest_path)
        backup = self.path(command.params["backup_path"])
        if backup.exists():
            raise FileExistsError(f"Backup already exists: {backup}")
        backup.parent.mkdir(parents=True, exist_ok=True)
        target.rename(backup)
        source.rename(target)
        return {}

    def _read_headers(self, command):
        answers = []
        for name in command.params["files"]:
            data = (self._folder(command.source_path) / name).read_bytes()
            answers.append({"name": name, "size": len(data), "ranges": [[0, base64.b64encode(data).decode()]]})
        return {"files": answers}
