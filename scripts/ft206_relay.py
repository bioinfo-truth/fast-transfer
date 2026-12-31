"""Storage adapter. Credentials stay outside the repository and worker plans."""

import hashlib
import os
import re

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError as ClientError  # re-exported for ft_url


def client():
    endpoint = os.environ.get("FT_STORAGE_ENDPOINT", "").rstrip("/")
    bucket = os.environ.get("FT_STORAGE_BUCKET", "")
    if (
        not re.fullmatch(r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com", endpoint)
        or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket)
        or hashlib.sha256((endpoint + "/" + bucket).encode()).hexdigest()
        != os.environ.get("FT_STORAGE_PIN")
    ):
        raise ValueError("invalid-storage-binding")
    return boto3.client(
        "s3",
        region_name="auto",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["FT_STORAGE_KEY_ID"],
        aws_secret_access_key=os.environ["FT_STORAGE_SECRET"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=8,
            read_timeout=15,
            retries={"max_attempts": 0},
            proxies={},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    ), bucket
