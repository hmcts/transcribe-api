"""Azure Storage utilities for connection management and blob operations."""

import logging
import mimetypes
from collections.abc import AsyncIterable, AsyncIterator
from pathlib import Path
from urllib.parse import quote

import anyio
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import BlobServiceClient as AsyncBlobServiceClient

from transcribe_api.runtime.settings_recording import get_settings
from transcribe_api.stt.uninterrupted import run_to_completion

logger = logging.getLogger(__name__)


_FILE_UPLOAD_BLOCK_BYTES = 4 * 1024 * 1024


def _sanitize_for_log(value: object) -> str:
    """Stringify and repr-wrap value to prevent log injection via control characters."""
    return repr(str(value))


# =============================================================================
# Blob Management Functions
# =============================================================================


class AsyncAzureBlobManager:
    """Async version of Azure Blob Storage manager.

    This class provides asynchronous methods for creating, deleting, and
    checking the existence of blobs in Azure Storage.

    Uses DefaultAzureCredential for authentication which supports:
    - Managed Identity in Azure environments
    - Azure CLI credentials in local development (az login)
    """

    def __init__(self):
        settings = get_settings()
        self.account_name = settings.AZURE_STORAGE_ACCOUNT_NAME
        self.container_name = settings.AZURE_STORAGE_CONTAINER_NAME
        self.account_url = f"https://{self.account_name}.blob.core.windows.net"
        self._connection_string = settings.AZURE_STORAGE_CONNECTION_STRING
        # Only create DefaultAzureCredential when no connection string is configured.
        # In deployed envs Managed Identity is used; locally a connection string avoids
        # mounting ~/.azure into the container.
        self.credential = None if self._connection_string else DefaultAzureCredential()

    def _blob_service_client(self, **kwargs) -> AsyncBlobServiceClient:
        if self._connection_string:
            return AsyncBlobServiceClient.from_connection_string(self._connection_string, **kwargs)
        return AsyncBlobServiceClient(account_url=self.account_url, credential=self.credential, **kwargs)

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - ensure credential is closed."""
        await self.close()

    async def close(self):
        """Close the credential and clean up resources.

        Shielded from cancellation: this often runs as cleanup after a client
        disconnect, inside a cancel scope that would otherwise cut the close
        short and leak the credential's aiohttp session.
        """
        try:
            if self.credential:
                with anyio.CancelScope(shield=True):
                    await self.credential.close()
                logger.debug("Closed DefaultAzureCredential for Blob Storage")
        except Exception as e:
            logger.warning(f"Error closing credential: {e}")

    async def check_container(self, container_name: str | None = None) -> None:
        """Health check (DIAAT-277): read a container's properties; raises on failure.

        The cheapest read-only call that proves the account is reachable, the identity
        is authorised and the container exists. Not traced: it runs every minute.
        """
        async with self._blob_service_client() as blob_service:
            container = blob_service.get_container_client(container_name or self.container_name)
            await container.get_container_properties(tracing_options={"enabled": False})

    def build_blob_url(self, blob_name: str, container_name: str | None = None) -> str:
        """Return a plain (no-SAS) blob URL for Azure Speech batch transcription.

        Speech fetches this URL itself and reads the blob as its own
        system-assigned managed identity. hmcts/transcribe-shared-infrastructure
        makes that possible: ai-services.tf puts this storage account's blob host
        in the Speech account's outbound FQDN allowlist (outbound access is
        restricted by Azure Policy), and storage.tf grants the Speech identity
        Storage Blob Data Reader on the account, which the storage firewall's
        "trusted Azure services" bypass then lets through. Keep this SAS-free:
        Microsoft's docs say a SAS alongside managed-identity access makes the
        request fail. The user-delegation SAS helpers in stt/utils.py are for
        browser uploads and downloads, not for Speech.
        """
        container = container_name or self.container_name
        return f"{self.account_url}/{container}/{quote(blob_name, safe='/')}"

    async def create_blob_from_bytes(
        self, content: bytes, blob_name: str, container_name: str | None = None
    ) -> bool:
        """Create a blob from bytes content (async).

        Parameters
        ----------
        content : bytes
            The bytes content to upload.
        blob_name : str
            Name of the blob in Azure Storage.
        container_name : str, optional
            Container name. If None, uses the default container from settings.

        Returns
        -------
        bool
            True if successful, False otherwise.
        """
        container = container_name or self.container_name
        container_safe = _sanitize_for_log(container)
        blob_safe = _sanitize_for_log(blob_name)

        try:
            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                await blob_client.upload_blob(content, overwrite=True)

            logger.info(f"Successfully created blob from bytes: {container_safe}/{blob_safe}")
        except ResourceExistsError:
            logger.warning(f"Blob already exists: {container_safe}/{blob_safe}")
            return False
        except Exception as e:
            logger.error(
                f"Failed to create blob {container_safe}/{blob_safe}: {_sanitize_for_log(e)}"
            )
            return False
        else:
            return True

    async def create_blob_from_file(
        self,
        file_path: Path,
        blob_name: str,
        container_name: str | None = None,
        max_concurrency: int | None = None,
    ) -> bool:
        """Create a blob from a local file (async).

        Parameters
        ----------
        file_path : Path
            Path to the local file to upload.
        blob_name : str
            Name of the blob in Azure Storage.
        container_name : str, optional
            Container name. If None, uses the default container from settings.
        max_concurrency : int, optional
            How many blocks are sent in parallel (the SDK's ``max_concurrency``). None keeps the
            SDK's default of one at a time; n holds up to n blocks (4 MiB each) in memory.

        Returns
        -------
        bool
            True if successful, False otherwise.
        """
        container = container_name or self.container_name
        container_safe = _sanitize_for_log(container)
        blob_safe = _sanitize_for_log(blob_name)
        file_path_safe = _sanitize_for_log(file_path)
        upload_options = {} if max_concurrency is None else {"max_concurrency": max_concurrency}

        try:
            # Upload in 4 MiB blocks. The SDK's default reads any file up to
            # 64 MiB whole into memory for a single request; a recording's WAV
            # is about 115 MB per hour of audio.
            async with self._blob_service_client(
                max_single_put_size=_FILE_UPLOAD_BLOCK_BYTES,
                max_block_size=_FILE_UPLOAD_BLOCK_BYTES,
            ) as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)

                # Infer content type from file extension so Azure serves
                # the correct Content-Type header on download.  Falls back
                # to application/octet-stream for unknown extensions.
                content_type, _ = mimetypes.guess_type(str(file_path))
                content_settings = (
                    ContentSettings(content_type=content_type) if content_type else None
                )

                # Upload the file
                with file_path.open("rb") as data:
                    await blob_client.upload_blob(
                        data,
                        overwrite=True,
                        content_settings=content_settings,
                        **upload_options,
                    )

            logger.info(f"Successfully created blob: {container_safe}/{blob_safe}")
        except FileNotFoundError:
            logger.error(f"File not found: {file_path_safe}")
            return False
        except ResourceExistsError:
            logger.warning(f"Blob already exists: {container_safe}/{blob_safe}")
            return False
        except Exception as e:
            logger.error(
                f"Failed to create blob {container_safe}/{blob_safe}: {_sanitize_for_log(e)}"
            )
            return False
        else:
            return True

    async def create_blob_from_chunks(
        self,
        chunks: AsyncIterable[bytes],
        length: int,
        blob_name: str,
        content_type: str,
        container_name: str | None = None,
    ) -> bool:
        """Create a blob from chunks the caller reads (async), in 4 MiB blocks as create_blob_from_file
        uploads a file, so a caller can read a file off the event loop. Never replaces a blob: False if
        one exists, or on any other failure (logged)."""
        container = container_name or self.container_name
        container_safe = _sanitize_for_log(container)
        blob_safe = _sanitize_for_log(blob_name)
        try:
            async with self._blob_service_client(
                max_single_put_size=_FILE_UPLOAD_BLOCK_BYTES,
                max_block_size=_FILE_UPLOAD_BLOCK_BYTES,
            ) as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                await blob_client.upload_blob(
                    chunks,
                    length=length,
                    overwrite=False,
                    content_settings=ContentSettings(content_type=content_type),
                )
        except ResourceExistsError:
            logger.warning(f"Blob already exists: {container_safe}/{blob_safe}")
            return False
        except Exception as e:
            logger.error(f"Failed to create blob {container_safe}/{blob_safe}: {_sanitize_for_log(e)}")
            return False
        logger.info(f"Successfully created blob: {container_safe}/{blob_safe}")
        return True

    async def delete_blob(
        self, blob_name: str, container_name: str | None = None, delete_snapshots: str = "include"
    ) -> bool:
        """Delete a blob from Azure Storage (async).

        Parameters
        ----------
        blob_name : str
            Name of the blob to delete.
        container_name : str, optional
            Container name. If None, uses the default container from settings.
        delete_snapshots : str, optional
            How to handle snapshots. Options: "include", "only", None.
            Default is "include".

        Returns
        -------
        bool
            True if the blob was deleted, False if it did not exist.

        Raises
        ------
        Exception
            On a genuine storage error (anything other than not-found), so
            callers can distinguish "already gone" from "delete failed".
        """
        try:
            container = container_name or self.container_name

            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                await blob_client.delete_blob(delete_snapshots=delete_snapshots)

            logger.info(f"Successfully deleted blob: {container}/{blob_name}")
        except ResourceNotFoundError:
            # Not found is idempotent success for callers: there is nothing
            # left to remove. Distinguished from a genuine storage error
            # (re-raised below) so a delete endpoint can 502 on the latter
            # while treating this as "already deleted".
            logger.warning(f"Blob not found: {container}/{blob_name}")
            return False
        except Exception as e:
            logger.error(f"Failed to delete blob {container}/{blob_name}: {e}")
            raise
        else:
            return True

    async def blob_exists(self, blob_name: str, container_name: str | None = None) -> bool:
        """Check if a blob exists in Azure Storage (async).

        Parameters
        ----------
        blob_name : str
            Name of the blob to check.
        container_name : str, optional
            Container name. If None, uses the default container from settings.

        Returns
        -------
        bool
            True if blob exists, False otherwise.
        """
        try:
            container = container_name or self.container_name

            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                return await blob_client.exists()

        except Exception as e:
            logger.error(f"Failed to check if blob exists {container}/{blob_name}: {e}")
            return False

    async def list_blobs_in_prefix(
        self, prefix: str, container_name: str | None = None, include_metadata: bool = True
    ) -> list[dict]:
        """List all non-deleted blobs with a given prefix (async).

        Parameters
        ----------
        prefix : str
            The prefix to filter blobs by (e.g., "user-uploads/").
        container_name : str, optional
            Container name. If None, uses the default container from settings.
        include_metadata : bool, optional
            Whether to include blob metadata in results. Default is True.

        Returns
        -------
        list[dict]
            List of dictionaries containing blob information:
            - name: str (blob name/path)
            - metadata: dict (blob metadata if include_metadata=True)
            - last_modified: datetime
            - size: int (blob size in bytes)
        """
        try:
            container = container_name or self.container_name
            blobs = []

            async with self._blob_service_client() as blob_service:
                container_client = blob_service.get_container_client(container)

                # List blobs with the given prefix
                # By default, this excludes soft-deleted blobs
                async for blob in container_client.list_blobs(
                    name_starts_with=prefix, include=["metadata"] if include_metadata else None
                ):
                    blob_info = {
                        "name": blob.name,
                        "last_modified": blob.last_modified,
                        "size": blob.size,
                    }
                    if include_metadata:
                        blob_info["metadata"] = blob.metadata or {}
                    blobs.append(blob_info)

            logger.info(
                f"Listed {len(blobs)} blobs with prefix '{prefix}' in container '{container}'"
            )

        except Exception as e:
            logger.error(
                f"Failed to list blobs with prefix '{prefix}' in container '{container}': {e}"
            )
            return []
        else:
            return blobs

    async def find_blob_names(self, prefix: str, container_name: str | None = None) -> list[str]:
        """The names of the blobs that start with ``prefix``. Unlike list_blobs_in_prefix, a storage
        failure is raised, not turned into an empty list: a caller that must tell "there is none"
        from "could not look" (POST /jobs) needs the difference."""
        container = container_name or self.container_name
        names: list[str] = []
        async with self._blob_service_client() as blob_service:
            container_client = blob_service.get_container_client(container)
            async for blob in container_client.list_blobs(name_starts_with=prefix):
                names.append(blob.name)
        return names

    async def get_blob_metadata(self, blob_name: str, container_name: str | None = None) -> dict:
        """Get metadata for a specific blob (async).

        Parameters
        ----------
        blob_name : str
            Name of the blob.
        container_name : str, optional
            Container name. If None, uses the default container from settings.

        Returns
        -------
        dict
            Dictionary containing blob metadata. Empty dict if blob not found or error.
        """
        try:
            container = container_name or self.container_name

            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                properties = await blob_client.get_blob_properties()
                return properties.metadata or {}

        except ResourceNotFoundError:
            logger.warning(f"Blob not found when getting metadata: {container}/{blob_name}")
            return {}
        except Exception as e:
            logger.error(f"Failed to get metadata for blob {container}/{blob_name}: {e}")
            return {}

    async def set_blob_metadata(
        self, blob_name: str, metadata: dict, container_name: str | None = None
    ) -> bool:
        """Set metadata on a specific blob (async).

        Parameters
        ----------
        blob_name : str
            Name of the blob.
        metadata : dict
            Dictionary of metadata key-value pairs to set on the blob.
            Keys must be valid HTTP header names (alphanumeric + underscore).
        container_name : str, optional
            Container name. If None, uses the default container from settings.

        Returns
        -------
        bool
            True if successful, False otherwise.
        """
        try:
            container = container_name or self.container_name

            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                await blob_client.set_blob_metadata(metadata=metadata)

            logger.info(f"Successfully set metadata on blob: {container}/{blob_name}")

        except ResourceNotFoundError:
            logger.error(f"Blob not found when setting metadata: {container}/{blob_name}")
            return False
        except Exception as e:
            logger.error(f"Failed to set metadata on blob {container}/{blob_name}: {e}")
            return False
        else:
            return True

    async def get_blob_size(self, blob_name: str, container_name: str | None = None) -> int | None:
        """Return a blob's size in bytes, or None if it doesn't exist."""
        container = container_name or self.container_name
        try:
            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                properties = await blob_client.get_blob_properties()
                return properties.size
        except ResourceNotFoundError:
            return None

    async def download_blob_range(
        self, blob_name: str, start: int, length: int, container_name: str | None = None
    ) -> bytes | None:
        """Download a byte range of a blob's content (async). None if it doesn't exist.

        Used to serve HTTP Range requests (e.g. audio playback seeking)
        without pulling the whole blob into memory.
        """
        container = container_name or self.container_name
        try:
            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
                download_stream = await blob_client.download_blob(offset=start, length=length)
                return await download_stream.readall()
        except ResourceNotFoundError:
            return None

    async def stream_blob_range(
        self, blob_name: str, start: int, length: int, container_name: str | None = None
    ) -> AsyncIterator[bytes]:
        """Stream a byte range of a blob's content in fixed-size chunks.

        Unlike download_blob_range(), this never buffers the whole
        requested range in memory at once — needed so serving a large
        (potentially multi-hour) recording for HTTP Range playback doesn't
        cause a memory spike proportional to the recording's length.
        Callers should confirm the blob exists (e.g. via get_blob_size)
        before starting to stream it, since once the caller has begun
        writing a streaming HTTP response, a not-found error surfacing
        mid-stream can no longer be turned into a clean 404.
        """
        container = container_name or self.container_name
        # Not `async with`: when a client disconnects, Starlette cancels the
        # stream through an anyio cancel scope that re-cancels every await
        # inside it, so an unshielded close is cut short and leaks the
        # client's aiohttp session and its connections to storage.
        blob_service = self._blob_service_client()
        try:
            blob_client = blob_service.get_blob_client(container=container, blob=blob_name)
            download_stream = await blob_client.download_blob(offset=start, length=length)
            async for chunk in download_stream.chunks():
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await blob_service.close()

    async def download_blob_to_file(
        self, blob_name: str, file_path: Path, container_name: str | None = None
    ) -> bool:
        """Download a blob to a local file (async).

        Parameters
        ----------
        blob_name : str
            Name/path of the blob to download.
        file_path : Path
            Local file path where the blob content should be written.
        container_name : str, optional
            Container name. If None, uses the default container from settings.

        Returns
        -------
        bool
            True if download successful, False otherwise.

        Raises
        ------
        FileNotFoundError
            If the blob doesn't exist in storage.
        """
        try:
            container = container_name or self.container_name

            async with self._blob_service_client() as blob_service:
                blob_client = blob_service.get_blob_client(container=container, blob=blob_name)

                # Check if blob exists first
                if not await blob_client.exists():
                    logger.error(f"Blob not found: {container}/{blob_name}")
                    error_msg = "Blob not found"
                    raise FileNotFoundError(error_msg)

                # Download blob content a chunk at a time: a recording's original can be
                # a gigabyte, and the worker's memory is 2 GiB.
                download_stream = await blob_client.download_blob()
                # Every open, write and close runs in a thread that is waited for through a cancellation: it must
                # not go on writing (or recreate the file) after the task has let go of the directory.
                out = await run_to_completion(open, file_path, "wb")
                try:
                    async for chunk in download_stream.chunks():
                        await run_to_completion(out.write, chunk)
                finally:
                    await run_to_completion(out.close)

            logger.info(f"Successfully downloaded blob {container}/{blob_name} to {file_path}")

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Failed to download blob {container}/{blob_name}: {e}")
            return False
        else:
            return True
