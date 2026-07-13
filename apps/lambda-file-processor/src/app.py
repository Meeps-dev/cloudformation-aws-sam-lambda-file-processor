import base64
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List

import boto3  # pyright: ignore[reportMissingImports]
from botocore.exceptions import ClientError # pyright: ignore[reportMissingImports]


logger = logging.getLogger()
logger.setLevel(logging.INFO)

PROJECT_NAME = os.environ.get("PROJECT_NAME", "meeps")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")
TABLE_NAME = os.environ["TABLE_NAME"]
UPLOAD_BUCKET_NAME = os.environ["UPLOAD_BUCKET_NAME"]
PROCESSING_QUEUE_URL = os.environ["PROCESSING_QUEUE_URL"]
NOTIFICATION_TOPIC_ARN = os.environ["NOTIFICATION_TOPIC_ARN"]
DEPLOYMENT_VERSION = os.environ.get("DEPLOYMENT_VERSION", "unknown")
METADATA_TTL_DAYS = int(os.environ.get("METADATA_TTL_DAYS", "30"))

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)

s3_client = boto3.client("s3")
sqs_client = boto3.client("sqs")
sns_client = boto3.client("sns")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def expiration_time() -> int:
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=METADATA_TTL_DAYS
    )
    return int(expires_at.timestamp())


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)

    raise TypeError(
        f"{type(value).__name__} is not JSON serializable"
    )


def create_response(
    status_code: int,
    body: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
        },
        "body": json.dumps(body, default=json_default),
    }


def parse_request_body(event: Dict[str, Any]) -> Dict[str, Any]:
    raw_body = event.get("body") or "{}"

    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode("utf-8")

    body = json.loads(raw_body)

    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")

    return body


def is_sqs_event(event: Dict[str, Any]) -> bool:
    records = event.get("Records", [])

    return bool(
        records
        and records[0].get("eventSource") == "aws:sqs"
    )


def is_s3_eventbridge_event(event: Dict[str, Any]) -> bool:
    return (
        event.get("source") == "aws.s3"
        and event.get("detail-type") == "Object Created"
    )


def is_scheduled_event(event: Dict[str, Any]) -> bool:
    return (
        event.get("source") == "meeps.scheduler"
        or event.get("detail-type") == "ScheduledProcessing"
    )


def enqueue_job(job: Dict[str, Any]) -> Dict[str, Any]:
    job.setdefault("jobId", str(uuid.uuid4()))
    job.setdefault("queuedAt", now_iso())

    sqs_client.send_message(
        QueueUrl=PROCESSING_QUEUE_URL,
        MessageBody=json.dumps(job),
    )

    logger.info(
        json.dumps(
            {
                "message": "job_queued",
                "jobId": job["jobId"],
                "jobType": job.get("jobType"),
            }
        )
    )

    return job


def handle_api_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, Any]:
    method = event.get("httpMethod", "")
    path = event.get("path", "")

    if method == "GET" and path.endswith("/health"):
        return create_response(
            200,
            {
                "status": "healthy",
                "service": "meeps-file-processor",
                "environment": ENVIRONMENT,
                "uploadBucket": UPLOAD_BUCKET_NAME,
                "requestId": request_id,
            },
        )

    if method == "GET" and path.endswith("/deployment"):
        return create_response(
            200,
            {
                "service": "meeps-file-processor",
                "deploymentVersion": DEPLOYMENT_VERSION,
                "environment": ENVIRONMENT,
                "requestId": request_id,
            },
        )

    if method == "POST" and path.endswith("/metadata"):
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
            "processingStatus": "created",
            "createdAt": now_iso(),
            "expiresAt": expiration_time(),
        }

        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(id)",
        )

        return create_response(
            201,
            {
                "message": "Metadata created successfully",
                "item": item,
                "requestId": request_id,
            },
        )

    if method == "GET" and path.endswith("/metadata"):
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

    if method == "POST" and path.endswith("/jobs"):
        body = parse_request_body(event)

        job_id = str(uuid.uuid4())
        metadata_id = f"job#{job_id}"

        job = {
            "jobId": job_id,
            "jobType": body.get("jobType", "manual-processing"),
            "metadataId": metadata_id,
            "fileName": body.get("fileName", "manual-job"),
            "sourceType": "api",
        }

        table.put_item(
            Item={
                "id": metadata_id,
                "sourceType": "api-job",
                "jobId": job_id,
                "jobType": job["jobType"],
                "processingStatus": "queued",
                "createdAt": now_iso(),
                "expiresAt": expiration_time(),
            }
        )

        enqueue_job(job)

        return create_response(
            202,
            {
                "message": "Job queued successfully",
                "job": job,
                "requestId": request_id,
            },
        )

    return create_response(
        404,
        {
            "message": "Route not found",
            "method": method,
            "path": path,
            "requestId": request_id,
        },
    )


def handle_s3_eventbridge_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, Any]:
    detail = event["detail"]
    bucket_name = detail["bucket"]["name"]
    object_data = detail["object"]
    object_key = object_data["key"]

    object_head = s3_client.head_object(
        Bucket=bucket_name,
        Key=object_key,
    )

    event_identifier = (
        object_data.get("sequencer")
        or object_data.get("etag")
        or event.get("id")
    )

    metadata_id = (
        f"s3#{bucket_name}#{object_key}#{event_identifier}"
    )

    item = {
        "id": metadata_id,
        "sourceType": "s3-eventbridge",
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
        "eTag": object_data.get("etag", ""),
        "processingStatus": "queued",
        "eventTime": event.get("time", now_iso()),
        "createdAt": now_iso(),
        "expiresAt": expiration_time(),
    }

    table.put_item(Item=item)

    job = enqueue_job(
        {
            "jobType": "process-s3-upload",
            "metadataId": metadata_id,
            "bucket": bucket_name,
            "objectKey": object_key,
            "sourceType": "s3-eventbridge",
        }
    )

    logger.info(
        json.dumps(
            {
                "message": "s3_event_processed",
                "requestId": request_id,
                "metadataId": metadata_id,
                "jobId": job["jobId"],
                "bucket": bucket_name,
                "objectKey": object_key,
            }
        )
    )

    return {
        "message": "S3 event processed",
        "metadataId": metadata_id,
        "jobId": job["jobId"],
    }


def handle_scheduled_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, Any]:
    job_id = str(uuid.uuid4())
    metadata_id = f"schedule#{job_id}"

    table.put_item(
        Item={
            "id": metadata_id,
            "sourceType": "eventbridge-scheduler",
            "jobId": job_id,
            "processingStatus": "queued",
            "createdAt": now_iso(),
            "expiresAt": expiration_time(),
        }
    )

    enqueue_job(
        {
            "jobId": job_id,
            "jobType": "scheduled-processing",
            "metadataId": metadata_id,
            "sourceType": "eventbridge-scheduler",
        }
    )

    logger.info(
        json.dumps(
            {
                "message": "scheduled_job_queued",
                "requestId": request_id,
                "jobId": job_id,
            }
        )
    )

    return {
        "message": "Scheduled job queued",
        "jobId": job_id,
    }


def handle_sqs_event(
    event: Dict[str, Any],
    request_id: str,
) -> Dict[str, List[Dict[str, str]]]:
    failures: List[Dict[str, str]] = []

    for record in event.get("Records", []):
        message_id = record["messageId"]

        try:
            job = json.loads(record["body"])

            job_id = job.get("jobId", message_id)
            metadata_id = job.get(
                "metadataId",
                f"job#{job_id}",
            )

            table.update_item(
                Key={"id": metadata_id},
                UpdateExpression=(
                    "SET processingStatus = :status, "
                    "processedAt = :processed"
                ),
                ExpressionAttributeValues={
                    ":status": "completed",
                    ":processed": now_iso(),
                },
            )

            notification = {
                "message": "Processing job completed",
                "jobId": job_id,
                "jobType": job.get("jobType"),
                "metadataId": metadata_id,
                "environment": ENVIRONMENT,
            }

            sns_client.publish(
                TopicArn=NOTIFICATION_TOPIC_ARN,
                Subject="Meeps processing job completed",
                Message=json.dumps(notification),
            )

            logger.info(
                json.dumps(
                    {
                        "message": "sqs_job_completed",
                        "requestId": request_id,
                        **notification,
                    }
                )
            )

        except Exception:
            logger.exception(
                "SQS record processing failed",
                extra={
                    "messageId": message_id,
                    "requestId": request_id,
                },
            )

            failures.append(
                {
                    "itemIdentifier": message_id,
                }
            )

    return {
        "batchItemFailures": failures,
    }


def lambda_handler(
    event: Dict[str, Any],
    context: Any,
) -> Dict[str, Any]:
    request_id = getattr(
        context,
        "aws_request_id",
        "unknown",
    )

    logger.info(
        json.dumps(
            {
                "message": "event_received",
                "requestId": request_id,
                "event": event,
            },
            default=str,
        )
    )

    try:
        if is_sqs_event(event):
            return handle_sqs_event(event, request_id)

        if is_s3_eventbridge_event(event):
            return handle_s3_eventbridge_event(
                event,
                request_id,
            )

        if is_scheduled_event(event):
            return handle_scheduled_event(
                event,
                request_id,
            )

        if event.get("httpMethod"):
            return handle_api_event(event, request_id)

        raise ValueError("Unsupported event type")

    except (json.JSONDecodeError, ValueError) as error:
        logger.exception("Invalid request or event")

        if event.get("httpMethod"):
            return create_response(
                400,
                {
                    "message": str(error),
                    "requestId": request_id,
                },
            )

        raise

    except ClientError:
        logger.exception("AWS service operation failed")

        if event.get("httpMethod"):
            return create_response(
                500,
                {
                    "message": "AWS service operation failed",
                    "requestId": request_id,
                },
            )

        raise

    except Exception:
        logger.exception("Unexpected Lambda error")

        if event.get("httpMethod"):
            return create_response(
                500,
                {
                    "message": "Internal server error",
                    "requestId": request_id,
                },
            )

        raise