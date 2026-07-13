import base64
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict
from urllib.parse import unquote_plus

import boto3 # type: ignore[reportMissingImports]
from botocore.exceptions import ClientError # type: ignore[reportMissingImports]


logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ["TABLE_NAME"]
PROJECT_NAME = os.environ.get("PROJECT_NAME", "meeps")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
UPLOAD_BUCKET_NAME = os.environ.get("UPLOAD_BUCKET_NAME", "")
DEPLOYMENT_VERSION = os.environ.get(
    "DEPLOYMENT_VERSION",
    "unknown",
)

METADATA_TTL_DAYS = int(
    os.environ.get("METADATA_TTL_DAYS", "30")
)

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
s3_client = boto3.client("s3")


def json_default(value: Any) -> Any:
    """Convert DynamoDB numbers into JSON-compatible values."""
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)

    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def create_response(status_code: int, body: Dict[str, Any]) -> Dict[str, Any]:
    """Create an API Gateway Lambda proxy response."""
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
        },
        "body": json.dumps(body, default=json_default),
    }


def parse_request_body(event: Dict[str, Any]) -> Dict[str, Any]:
    """Parse an API Gateway JSON request body."""
    raw_body = event.get("body") or "{}"

    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode("utf-8")

    body = json.loads(raw_body)

    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")

    return body


def is_s3_event(event: Dict[str, Any]) -> bool:
    """Determine whether Lambda received an S3 notification."""
    records = event.get("Records", [])

    return bool(
        records
        and records[0].get("eventSource") == "aws:s3"
    )

def get_expiration_time() -> int:
    """Return a DynamoDB TTL value in Unix epoch seconds."""

    expires_at = datetime.now(timezone.utc) + timedelta(
        days=METADATA_TTL_DAYS
    )

    return int(expires_at.timestamp())


def handle_s3_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, Any]:
    """Process S3 upload records and store their metadata."""

    processed_objects = []

    for record in event.get("Records", []):
        if record.get("eventSource") != "aws:s3":
            continue

        s3_data = record["s3"]
        bucket_name = s3_data["bucket"]["name"]
        object_data = s3_data["object"]

        # S3 object keys in notifications are URL encoded.
        object_key = unquote_plus(object_data["key"])

        logger.info(
            json.dumps(
                {
                    "message": "s3_object_received",
                    "requestId": request_id,
                    "bucket": bucket_name,
                    "objectKey": object_key,
                    "eventName": record.get("eventName"),
                    "eventTime": record.get("eventTime"),
                }
            )
        )

        # Confirms that Lambda has permission to read the uploaded object.
        object_head = s3_client.head_object(
            Bucket=bucket_name,
            Key=object_key,
        )

        event_time = record.get(
            "eventTime",
            datetime.now(timezone.utc).isoformat(),
        )

        sequencer = object_data.get("sequencer", event_time)

        # A deterministic ID prevents an exact duplicate S3 event
        # from creating another DynamoDB item.
        metadata_id = (
            f"s3#{bucket_name}#{object_key}#{sequencer}"
        )

        item = {
            "id": metadata_id,
            "sourceType": "s3",
            "bucket": bucket_name,
            "objectKey": object_key,
            "size": object_head.get(
                "ContentLength",
                object_data.get("size", 0),
            ),
            "contentType": object_head.get(
                "ContentType",
                "application/octet-stream",
            ),
            "eTag": str(object_data.get("eTag", "")).strip('"'),
            "sequencer": sequencer,
            "eventName": record.get(
                "eventName",
                "ObjectCreated",
            ),
            "eventTime": event_time,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "expiresAt": get_expiration_time(),
        }

        last_modified = object_head.get("LastModified")

        if last_modified:
            item["lastModified"] = last_modified.isoformat()

        user_metadata = object_head.get("Metadata", {})

        if user_metadata:
            item["userMetadata"] = user_metadata

        table.put_item(Item=item)

        logger.info(
            json.dumps(
                {
                    "message": "s3_metadata_stored",
                    "requestId": request_id,
                    "metadataId": metadata_id,
                    "bucket": bucket_name,
                    "objectKey": object_key,
                    "tableName": TABLE_NAME,
                }
            )
        )

        processed_objects.append(
            {
                "metadataId": metadata_id,
                "bucket": bucket_name,
                "objectKey": object_key,
            }
        )

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "message": "S3 event processed successfully",
                "processedCount": len(processed_objects),
                "objects": processed_objects,
                "requestId": request_id,
            }
        ),
    }


def handle_api_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, Any]:
    """Handle the Day 60 API Gateway endpoints."""

    http_method = event.get("httpMethod", "")
    request_path = event.get("path", "")

# GET /deployment-version
    if http_method == "GET" and request_path.endswith("/deployment-version"):
        return create_response(
            200,
            {
                "deploymentVersion": DEPLOYMENT_VERSION,
                "project": PROJECT_NAME,
                "environment": ENVIRONMENT,
                "requestId": request_id,
            },
        )

    # GET /health
    if http_method == "GET" and request_path.endswith("/health"):
        return create_response(
            200,
            {
                "status": "healthy",
                "service": "meeps-file-processor",
                "project": PROJECT_NAME,
                "environment": ENVIRONMENT,
                "uploadBucket": UPLOAD_BUCKET_NAME,
                "requestId": request_id,
            },
        )

    # POST /metadata
    if http_method == "POST" and request_path.endswith("/metadata"):
        body = parse_request_body(event)
        file_name = body.get("fileName")

        if not isinstance(file_name, str) or not file_name.strip():
            return create_response(
                400,
                {
                    "message": "fileName is required",
                    "requestId": request_id,
                },
            )

        item = {
            "id": str(body.get("id") or uuid.uuid4()),
            "sourceType": "api",
            "fileName": file_name.strip(),
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "expiresAt": get_expiration_time(),
        }

        for field in ["contentType", "bucket", "objectKey"]:
            value = body.get(field)

            if value is not None:
                item[field] = str(value)

        if body.get("size") is not None:
            item["size"] = Decimal(str(body["size"]))

        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(id)",
        )

        logger.info(
            json.dumps(
                {
                    "message": "api_metadata_created",
                    "requestId": request_id,
                    "metadataId": item["id"],
                }
            )
        )

        return create_response(
            201,
            {
                "message": "Metadata created successfully",
                **item,
                "requestId": request_id,
            },
        )

    # GET /metadata?id=<id>
    if http_method == "GET" and request_path.endswith("/metadata"):
        query_parameters = event.get("queryStringParameters") or {}
        metadata_id = query_parameters.get("id")

        if not metadata_id:
            return create_response(
                400,
                {
                    "message": "Query parameter 'id' is required",
                    "requestId": request_id,
                },
            )

        result = table.get_item(Key={"id": metadata_id})
        item = result.get("Item")

        if not item:
            return create_response(
                404,
                {
                    "message": "Metadata not found",
                    "id": metadata_id,
                    "requestId": request_id,
                },
            )

        return create_response(
            200,
            {
                "message": "Metadata retrieved successfully",
                "item": item,
                "requestId": request_id,
            },
        )

    return create_response(
        404,
        {
            "message": "Route not found",
            "method": http_method,
            "path": request_path,
            "requestId": request_id,
        },
    )


def lambda_handler(
    event: Dict[str, Any],
    context: Any,
) -> Dict[str, Any]:
    """Route incoming S3 and API Gateway events."""

    request_id = getattr(context, "aws_request_id", "unknown")
    received_s3_event = is_s3_event(event)

    logger.info(
        json.dumps(
            {
                "message": "event_received",
                "requestId": request_id,
                "eventSource": (
                    "s3" if received_s3_event else "api-gateway"
                ),
                "event": event,
            },
            default=str,
        )
    )

    try:
        if received_s3_event:
            return handle_s3_event(event, request_id)

        return handle_api_event(event, request_id)

    except (json.JSONDecodeError, ValueError) as error:
        logger.exception("Invalid request or event")

        if received_s3_event:
            raise

        return create_response(
            400,
            {
                "message": str(error),
                "requestId": request_id,
            },
        )

    except ClientError:
        logger.exception("AWS service operation failed")

        # Re-raise S3 processing failures so asynchronous retries can occur.
        if received_s3_event:
            raise

        return create_response(
            500,
            {
                "message": "AWS service operation failed",
                "requestId": request_id,
            },
        )

    except Exception:
        logger.exception("Unexpected Lambda error")

        if received_s3_event:
            raise

        return create_response(
            500,
            {
                "message": "Internal server error",
                "requestId": request_id,
            },
        )