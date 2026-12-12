"""Snapshots and private logs. Local disk in development, Cloud Storage in production."""

from __future__ import annotations

from pathlib import Path


class Storage:
    def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        raise NotImplementedError

    def get_bytes(self, key: str) -> bytes:
        raise NotImplementedError


class LocalStorage(Storage):
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        relative = Path(key)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("storage key must be a relative path")
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("storage key escapes the storage root")
        return path

    def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        del content_type
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def get_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()


class GCSStorage(Storage):
    def __init__(self, bucket_name: str):
        if not bucket_name:
            raise ValueError("PUBLICPAPERS_GCS_BUCKET is required for the gcs backend")
        from google.cloud import storage

        self.bucket = storage.Client().bucket(bucket_name)

    def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        blob = self.bucket.blob(key)
        blob.upload_from_string(data, content_type=content_type)
        return f"gs://{self.bucket.name}/{key}"

    def get_bytes(self, key: str) -> bytes:
        relative = Path(key)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("storage key must be a relative path")
        return self.bucket.blob(key).download_as_bytes()


def build_storage(backend: str, directory: str, bucket: str) -> Storage:
    if backend == "gcs":
        return GCSStorage(bucket)
    if backend != "local":
        raise ValueError(f"unknown storage backend {backend}")
    return LocalStorage(directory)
