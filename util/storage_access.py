#!/usr/bin/env python
# coding=UTF-8
"""
In-process access to the storage area.

Views must never issue HTTP requests back into the same Django instance to read
data they can read directly: a self-call occupies a second uwsgi worker while
the calling worker waits for it, so a handful of concurrent requests exhausts
the worker pool and the whole service stalls until the proxy times out.

The helpers below resolve storage paths and read metadata.json directly from the
file system instead. Results are cached briefly because the resolution involves
a stat per package version and a full parse of metadata.json, which is otherwise
repeated for every single request (an OAI-PMH harvester issues thousands).
"""

import json
import os
import threading
import time
import logging

from eatb.pairtree_storage import PairtreeStorage, make_storage_data_directory_path
from eatb.utils.fileutils import from_safe_filename

from config.configuration import config_path_storage

logger = logging.getLogger(__name__)

# Time in seconds a resolved storage version is reused before it is looked up again.
VERSION_CACHE_TTL = 60

_lock = threading.Lock()
_version_cache = {}
_metadata_cache = {}


def resolve_storage_path(identifier):
    """
    Resolve the storage data directory and the current version directory name of a package.

    Parameters:
    identifier (str): Package identifier, either raw or in safe filename form.

    Returns:
    tuple: (access_path, version) where access_path is the package's data directory
           and version is the current version directory name (e.g. 'v00001').
    """
    now = time.monotonic()
    with _lock:
        cached = _version_cache.get(identifier)
        if cached and cached[0] > now:
            return cached[1], cached[2]

    package_id = from_safe_filename(identifier)
    dpts = PairtreeStorage(config_path_storage)
    version = dpts.curr_version(package_id).replace("-", "0")
    access_path = make_storage_data_directory_path(package_id, config_path_storage)

    with _lock:
        _version_cache[identifier] = (now + VERSION_CACHE_TTL, access_path, version)
    return access_path, version


def metadata_file_path(identifier):
    """
    Get the path of a package's metadata.json in the storage area.

    Parameters:
    identifier (str): Package identifier.

    Returns:
    str: Absolute path of metadata.json (which is not guaranteed to exist).
    """
    access_path, version = resolve_storage_path(identifier)
    return os.path.join(access_path, version, "metadata", "metadata.json")


def read_package_metadata(identifier):
    """
    Read and parse the metadata.json of a package from the storage area.

    The parsed document is cached and invalidated when the file changes on disk.

    Parameters:
    identifier (str): Package identifier.

    Returns:
    dict: The parsed metadata, or None if metadata.json does not exist or is unreadable.
    """
    path = metadata_file_path(identifier)
    try:
        stat = os.stat(path)
    except OSError:
        logger.warning("Metadata file not found for identifier %s (%s)", identifier, path)
        return None

    signature = (stat.st_mtime_ns, stat.st_size)
    with _lock:
        cached = _metadata_cache.get(path)
        if cached and cached[0] == signature:
            return cached[1]

    try:
        with open(path, "r", encoding="utf-8") as metadata_file:
            metadata = json.load(metadata_file)
    except (OSError, ValueError) as err:
        logger.warning("Unable to read metadata for identifier %s: %s", identifier, err)
        return None

    with _lock:
        _metadata_cache[path] = (signature, metadata)
    return metadata


def is_public_access(metadata, ip_sub_file_path):
    """
    Check whether a file within a package is marked as publicly accessible.

    Parameters:
    metadata (dict): The package's parsed metadata.json.
    ip_sub_file_path (str): Path of the file relative to the package version directory.

    Returns:
    bool: True if the file is flagged 'isPublicAccess', False otherwise.
    """
    if not metadata:
        return False
    for repkey, representation in metadata.get("representations", {}).items():
        file_metadata = representation.get("file_metadata", {})
        file_key = ip_sub_file_path.replace(f'representations/{repkey}/data/', '')
        if file_key in file_metadata and file_metadata[file_key].get("isPublicAccess", False):
            return True
    return False
