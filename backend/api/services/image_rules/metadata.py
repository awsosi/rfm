"""
ExifTool tags of photos, without reading their pixels.

The share is only reachable from the Windows worker, and a program the worker
starts would not inherit the share account it impersonates. So the worker's
``read_headers`` command returns, for each photo, its size and the byte ranges
that are not pixel data, and the API rebuilds each photo as a sparse file of
the same length (holes where the pixels were) for one ExifTool process.
ExifTool never reads pixel data, so the tags are those of the original file.
"""

import asyncio
import base64
import json
import re
import tempfile
from pathlib import Path
from typing import List

from loguru import logger
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from api.schemas import WorkerRequest
from api.services.worker_service import unwrap_worker_data
from models import WorkerCommand

EXIFTOOL_TIMEOUT = 120
# Metadata of one photo above this is refused by the worker (a normal photo has a few kB)
MAX_HEADER_BYTES = 8 * 1024 * 1024
# The worker stops adding photos to one answer after this much
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_FILE_SIZE = 1 << 40

# Tags about the temporary copy rather than the photo
_LOCAL_TAGS = re.compile(r"^(SourceFile$|ExifTool:ExifToolVersion$|System:(?!FileSize$))")


class MetadataError(Exception):
    """Metadata could not be read; the message is Polish and shown to the user."""


async def run_exiftool(directory: Path) -> dict:
    """Tags of every file in ``directory`` by file name, from one ExifTool process."""
    try:
        process = await asyncio.create_subprocess_exec(
            # -config "" must come first: no user configuration (it is Perl code)
            "exiftool", "-config", "", "-j", "-n", "-G1", "-q", "-charset", "filename=utf8", str(directory),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise MetadataError("program ExifTool nie jest zainstalowany na serwerze")
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), EXIFTOOL_TIMEOUT)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise MetadataError("odczyt metadanych trwał zbyt długo")
    # Exit code 1 also means "some file had a problem"; the JSON says which
    if not stdout.strip():
        logger.error(f"ExifTool returned nothing (exit {process.returncode}): {stderr.decode(errors='replace')[:500]}")
        raise MetadataError("ExifTool nie zwrócił metadanych")
    return {
        Path(item["SourceFile"]).name: {k: v for k, v in item.items() if not _LOCAL_TAGS.match(k)}
        for item in json.loads(stdout)
    }


def _local_name(index: int, name: str) -> str:
    """A safe name on the API host; ExifTool looks at the extension of some types."""
    extension = name.rpartition(".")[2].lower()
    return f"{index}.{extension}" if re.fullmatch(r"[a-z0-9]{1,5}", extension) else f"{index}.bin"


def rebuild_file(target: Path, size: int, ranges: list) -> None:
    """Write ``ranges`` ([offset, base64]) into a sparse file of ``size`` bytes."""
    if not 0 <= size <= MAX_FILE_SIZE:
        raise ValueError(f"bad file size {size}")
    with open(target, "wb") as handle:
        handle.truncate(size)
        for offset, encoded in ranges:
            data = base64.b64decode(encoded)
            if offset < 0 or offset + len(data) > size:
                raise ValueError("range outside the file")
            handle.seek(offset)
            handle.write(data)


async def _fetch_headers(worker, path: str, names: List[str], worker_service, db: AsyncSession):
    """Yield the worker's header data per photo; several commands when it is a lot."""
    remaining = list(names)
    while remaining:
        response = await worker_service.send_command(
            worker,
            WorkerRequest(
                command="read_headers",
                source_path=path,
                params={
                    "files": remaining,
                    "max_file_bytes": MAX_HEADER_BYTES,
                    "max_total_bytes": MAX_RESPONSE_BYTES,
                },
            ),
            db,
        )
        items = unwrap_worker_data(response).get("files") or []
        command_id = getattr(response, "command_id", None)
        if command_id:
            # Commands are kept for a week; these answers are large and used once
            await db.execute(
                update(WorkerCommand).where(WorkerCommand.id == int(command_id)).values(response_data=None)
            )
            await db.commit()
        answered = {item.get("name") for item in items} & set(remaining)
        if not answered:
            raise MetadataError("worker nie zwrócił danych plików")
        for item in items:
            if item.get("name") in answered:
                yield item
        remaining = [name for name in remaining if name not in answered]


async def read_folder_metadata(worker, path: str, names: List[str], worker_service, db: AsyncSession) -> list:
    """
    ``[{"name", "tags", "error"}]`` for photos of a folder on the worker, in
    the order of ``names``. ``tags`` is None for a file that could not be read.

    Raises ``MetadataError`` (or a worker error) when nothing could be read.
    """
    if not names:
        return []
    errors, local = {}, {}
    with tempfile.TemporaryDirectory(prefix="rfm-exif-") as folder:
        directory = Path(folder)
        async for item in _fetch_headers(worker, path, names, worker_service, db):
            name = item["name"]
            if item.get("error"):
                errors[name] = str(item["error"])
                continue
            target = directory / _local_name(len(local), name)
            try:
                rebuild_file(target, int(item["size"]), item.get("ranges") or [])
            except (KeyError, TypeError, ValueError) as exc:
                target.unlink(missing_ok=True)
                errors[name] = f"niepoprawne dane pliku: {exc}"
                continue
            local[name] = target.name
        tags = await run_exiftool(directory) if local else {}

    return [
        {"name": name, "tags": tags.get(local.get(name)),
         "error": errors.get(name) or (None if local.get(name) in tags else "brak odpowiedzi ExifTool")}
        for name in names
    ]


async def read_uploaded_file(data_path: Path) -> dict:
    """Tags of one complete file on the API host ("Testuj na pliku")."""
    tags = await run_exiftool(data_path.parent)
    if data_path.name not in tags:
        raise MetadataError("ExifTool nie rozpoznał pliku")
    return tags[data_path.name]
