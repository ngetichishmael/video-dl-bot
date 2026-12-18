from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from pathlib import Path

from bot.downloader import IMAGE_EXTENSIONS

logger = logging.getLogger(__name__)


class Library:
    """Keeps downloaded photos and videos on disk as <root>/<download id>/<n>.<ext>.

    An empty folder means the files were dropped or can't be fetched again.
    """

    def __init__(self, root: Path, max_bytes: int) -> None:
        self._root = root
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        root.mkdir(parents=True, exist_ok=True)

    def _folder(self, download_id: int) -> Path:
        return self._root / str(download_id)

    def known(self, download_id: int) -> bool:
        return self._folder(download_id).is_dir()

    def files(self, download_id: int) -> list[Path]:
        folder = self._folder(download_id)
        if not folder.is_dir():
            return []
        media = (p for p in folder.iterdir() if p.stem.isdigit())
        return sorted(media, key=lambda p: int(p.stem))

    def thumbnail(self, file: Path) -> Path:
        return file.with_name(f"thumb-{file.stem}.jpg")

    def mark_unavailable(self, download_id: int) -> None:
        self._folder(download_id).mkdir(exist_ok=True)

    def add(self, download_id: int, sources: tuple[Path, ...]) -> None:
        with self._lock:
            # Built aside, then renamed, so the app never sees half a file.
            building = self._root / f"new-{download_id}"
            shutil.rmtree(building, ignore_errors=True)
            building.mkdir()
            try:
                for n, source in enumerate(sources):
                    file = building / f"{n}{source.suffix.lower()}"
                    shutil.copyfile(source, file)
                    _make_thumbnail(file, self.thumbnail(file))
                building.rename(self._folder(download_id))
            except BaseException:
                shutil.rmtree(building, ignore_errors=True)
                raise
            self._drop_oldest()

    def remove(self, download_id: int) -> None:
        with self._lock:
            shutil.rmtree(self._folder(download_id), ignore_errors=True)

    def _drop_oldest(self) -> None:
        sizes = {
            int(folder.name): sum(f.stat().st_size for f in folder.iterdir())
            for folder in self._root.iterdir()
            if folder.name.isdigit()
        }
        total = sum(sizes.values())
        for download_id in sorted(sizes)[:-1]:
            if total <= self._max_bytes:
                return
            if sizes[download_id]:
                for file in self._folder(download_id).iterdir():
                    file.unlink()
                total -= sizes[download_id]
                logger.info("Dropped stored files of #%s to save space", download_id)


def _make_thumbnail(source: Path, target: Path) -> None:
    pick = "" if source.suffix in IMAGE_EXTENSIONS else "thumbnail,"
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-i", str(source), "-frames:v", "1",
            "-vf", f"{pick}scale=384:384:force_original_aspect_ratio=increase",
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        logger.warning("No thumbnail for %s: %s", source, result.stderr.strip()[-200:])
