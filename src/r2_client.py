"""Cloudflare R2 客户端（boto3 / S3 兼容，path-style）。"""
import boto3
from botocore.config import Config

import config


def get_client():
    return boto3.client(
        "s3",
        endpoint_url=config.R2_ENDPOINT_URL,
        aws_access_key_id=config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=config.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )


def _skip_upload(key: str) -> bool:
    """PANQ_NO_UPLOAD=1（本地试跑）时跳过上传，只打印将上传的 key。"""
    if config.PANQ_NO_UPLOAD:
        print(f"[R2][NO_UPLOAD] 跳过上传: {key}")
        return True
    return False


def upload_file(local_path: str, key: str) -> None:
    """上传本地文件到 R2 指定 key。"""
    if _skip_upload(key):
        return
    client = get_client()
    client.upload_file(local_path, config.R2_BUCKET_NAME, key)
    print(f"[R2] 上传成功: {key}")


def upload_json(obj: dict, key: str) -> None:
    """上传 JSON 对象到 R2 指定 key（UTF-8 JSON，带 JSON Content-Type）。"""
    import json

    if _skip_upload(key):
        return
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    client = get_client()
    client.put_object(
        Bucket=config.R2_BUCKET_NAME,
        Key=key,
        Body=body,
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=60",
    )
    print(f"[R2] 上传成功: {key}")


def download_file(key: str, local_path: str) -> None:
    """从 R2 下载 key 到本地。"""
    import os
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    client = get_client()
    client.download_file(config.R2_BUCKET_NAME, key, local_path)
    print(f"[R2] 下载成功: {key} -> {local_path}")


def list_objects(prefix: str) -> list:
    """列举指定前缀下的对象 key 列表。"""
    client = get_client()
    keys = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=config.R2_BUCKET_NAME, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.append(obj["Key"])
    return keys


def presigned_url(key: str, expiry: int = 3600) -> str:
    """生成预签名 GET URL（默认 1 小时有效）。"""
    client = get_client()
    return client.generate_presigned_url(
        "get_object",
        Params={"Bucket": config.R2_BUCKET_NAME, "Key": key},
        ExpiresIn=expiry,
    )
