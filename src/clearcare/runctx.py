"""Run context: one audit month's config, paths, HTTP client, manifest and fetch log.

The manifest (``data/<month>/manifest.json``) records every input file a run used: the
resolved URL, how it was resolved (catalog vintage, quarter, ...), its SHA-256 and the
fetch time. A second run of the same month reads the manifest instead of re-resolving,
re-uses the cached file when its SHA-256 still matches, and otherwise re-downloads and
refuses to continue if the bytes changed (``SourceChanged``). That is what makes past
months reproducible.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clearcare.config import Config
from clearcare.http import PoliteClient, sha256_file
from clearcare.paths import RunPaths
from clearcare.provenance import PARSER_VERSIONS, FetchLog, Provenance

log = logging.getLogger(__name__)


class SourceChanged(RuntimeError):
    """A replayed input no longer has the SHA-256 recorded in the manifest."""


@dataclass
class InputFile:
    name: str
    url: str
    path: Path
    sha256: str
    fetched_at: str
    n_bytes: int
    meta: dict[str, Any] = field(default_factory=dict)

    def provenance(self, parser_name: str) -> Provenance:
        return Provenance(
            source_url=self.url,
            fetched_at=self.fetched_at,
            source_sha256=self.sha256,
            parser_name=parser_name,
            parser_version=PARSER_VERSIONS[parser_name],
        )


class Manifest:
    def __init__(self, path: Path, month: str) -> None:
        self.path = path
        if path.exists():
            self.data: dict[str, Any] = json.loads(path.read_text())
        else:
            self.data = {"month": month, "inputs": {}}

    def get(self, name: str) -> dict[str, Any] | None:
        return self.data["inputs"].get(name)

    def put(self, name: str, entry: dict[str, Any]) -> None:
        self.data["inputs"][name] = entry
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)


class RunContext:
    def __init__(
        self,
        cfg: Config,
        month: str,
        *,
        data_dir: str | Path | None = None,
        refresh: bool = False,
        client: PoliteClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.month = month
        self.paths = RunPaths.for_month(month, data_dir or cfg.scope.data_dir)
        self.refresh = refresh
        self.manifest = Manifest(self.paths.manifest, month)
        self.fetch_log = FetchLog(self.paths.fetch_log)
        self._client = client
        self._owns_client = client is None

    @property
    def client(self) -> PoliteClient:
        if self._client is None:
            self._client = PoliteClient.from_settings(
                self.cfg.scope.http, on_fetch=self.fetch_log.record
            )
        elif self._client.on_fetch is None:
            self._client.on_fetch = self.fetch_log.record
        return self._client

    def close(self) -> None:
        if self._client is not None and self._owns_client:
            self._client.close()

    def __enter__(self) -> RunContext:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ inputs

    def cache_path(self, name: str, suffix: str) -> Path:
        d = self.paths.cache / self.month
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{name}{suffix}"

    def input(
        self,
        name: str,
        resolve: Callable[[], tuple[str, dict[str, Any]]],
        *,
        suffix: str,
        allow_large: bool = False,
    ) -> InputFile:
        """Return a local copy of input `name`, resolving its URL only on the first run.

        `resolve()` returns ``(url, meta)``; it is called only when the manifest has no
        entry (or ``refresh`` is set).
        """
        prior = None if self.refresh else self.manifest.get(name)
        if prior:
            url, meta = prior["url"], prior.get("meta", {})
        else:
            url, meta = resolve()
        dest = self.cache_path(name, suffix)
        if prior and dest.exists() and sha256_file(str(dest)) == prior["sha256"]:
            log.info("%s: re-using cached %s (sha256 matches manifest)", name, dest.name)
            return InputFile(
                name, url, dest, prior["sha256"], prior["fetched_at"], prior["n_bytes"], meta
            )
        log.info("%s: downloading %s", name, url)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with self.client.stream(url, allow_large=allow_large) as dl, tmp.open("wb") as fh:
            for chunk in dl.iter_bytes():
                fh.write(chunk)
        rec = dl.record
        assert rec.sha256 is not None
        if prior and rec.sha256 != prior["sha256"]:
            tmp.unlink(missing_ok=True)
            raise SourceChanged(
                f"{name}: {url} now has sha256 {rec.sha256}, manifest says {prior['sha256']}. "
                "The source changed since this month was first run; re-run with --refresh "
                "to accept the new bytes (and record why in docs/decisions.md)."
            )
        os.replace(tmp, dest)
        fetched_at = prior["fetched_at"] if prior else rec.fetched_at
        entry = {
            "url": url,
            "final_url": rec.final_url,
            "sha256": rec.sha256,
            "n_bytes": rec.n_bytes,
            "fetched_at": fetched_at,
            "content_type": rec.content_type,
            "last_modified": rec.last_modified,
            "meta": meta,
        }
        self.manifest.put(name, entry)
        return InputFile(name, url, dest, rec.sha256, fetched_at, rec.n_bytes or 0, meta)
