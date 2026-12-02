"""Read content-addressed CAD assets without trusting catalog paths."""

from hashlib import sha256

MIB = 1024**2
GEOMETRY_LIMIT = 768 * MIB
IMAGE_LIMIT = 16 * MIB


def asset_key(customer, digest, suffix):
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid SHA-256 in feedback asset")
    namespace = sha256(customer.encode()).hexdigest()[:32]
    return f"{namespace}/{digest[:2]}/{digest}{suffix}"


def copy_verified(objects, customer, asset, suffixes, limit, output):
    size, digest, key = asset["bytes"], asset["sha256"], asset["key"]
    suffix = next((suffix for suffix in suffixes if key == asset_key(customer, digest, suffix)), None)
    if suffix is None or type(size) is not int or not 0 < size <= limit:
        raise ValueError("Feedback asset falls outside the allowed namespace, type or size")
    checksum = sha256()
    received = 0
    response = objects.client.get_object(Bucket=objects.bucket, Key=key)
    body = response["Body"]
    with body:
        for chunk in iter(lambda: body.read(MIB), b""):
            received += len(chunk)
            if received > size:
                raise ValueError("Feedback asset exceeds its declared length")
            checksum.update(chunk)
            output.write(chunk)
    if received != size or checksum.hexdigest() != digest:
        raise ValueError("Feedback asset length or checksum differs from the recorded version")
    return suffix


def copy_geometry(objects, customer, asset, path):
    with path.open("wb") as stream:
        suffix = copy_verified(objects, customer, asset, (".json", ".json.gz"), GEOMETRY_LIMIT, stream)
    if suffix == ".json.gz":
        path = path.rename(path.with_suffix(suffix))
    return path
