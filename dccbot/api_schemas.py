"""Marshmallow request and response schemas for the HTTP API."""

from marshmallow import Schema, fields, validate


class CancelTransferRequestSchema(Schema):
    """Schema for the /cancel endpoint."""

    server = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "IRC server address"})
    nick = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "Sender nickname (the user sending the file)"})
    filename = fields.Str(required=True, validate=validate.Length(min=1), metadata={"description": "Filename of the transfer to cancel"})


class JoinRequestSchema(Schema):
    """Schema for the /join endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to join",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to join",
        },
    )


class PartRequestSchema(Schema):
    """Schema for the /part endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to part",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to join",
        },
    )
    reason = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Reason for parting the channel",
        },
    )


class NickRequestSchema(Schema):
    """Schema for the /nick endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    nick = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "New nickname",
        },
    )


class MsgRequestSchema(Schema):
    """Schema for the /msg endpoint."""

    server = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "IRC server address",
        },
    )
    user = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "User to send the message to",
        },
    )
    message = fields.Str(
        required=True,
        validate=validate.Length(min=1),
        metadata={
            "description": "Message to send",
        },
    )
    channel = fields.Str(
        required=False,
        validate=validate.Length(min=1),
        metadata={
            "description": "Channel to send the message to",
        },
    )
    channels = fields.List(
        fields.Str(validate=validate.Length(min=1)),
        required=False,
        metadata={
            "description": "List of channels to send the message to",
        },
    )


class ChannelInfo(Schema):
    """Schema for the /info endpoint."""

    name = fields.Str()
    last_active = fields.DateTime()


class NetworkInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    nickname = fields.Str()
    channels = fields.List(
        fields.Nested(ChannelInfo),
    )


class TransferInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    filename = fields.Str()
    nick = fields.Str()
    host = fields.Str()
    size = fields.Int()
    received = fields.Int()
    speed = fields.Float()
    speed_avg = fields.Float()
    md5 = fields.Str(
        allow_none=True,
    )
    file_md5 = fields.Str(
        allow_none=True,
    )
    extract_status = fields.Str(
        allow_none=True,
        validate=validate.OneOf(["in_progress", "completed", "failed"]),
    )
    extracted_files = fields.List(
        fields.Str(),
        allow_none=True,
    )
    extract_error = fields.Str(
        allow_none=True,
    )
    status = fields.Str(
        validate=validate.OneOf(["started", "in_progress", "completed", "failed", "error", "cancelled"]),
    )
    error = fields.Str(
        allow_none=True,
    )
    resumed = fields.Bool()
    connected = fields.Bool()


class QueueItemInfo(Schema):
    """Schema for the /info endpoint."""

    message = fields.Str()
    channels = fields.List(
        fields.Str(),
        allow_none=True,
    )
    queued_at = fields.Float()


class QueueInfo(Schema):
    """Schema for the /info endpoint."""

    server = fields.Str()
    target = fields.Str()
    items = fields.List(
        fields.Nested(QueueItemInfo),
    )


class InfoResponseSchema(Schema):
    """Response Schema for the /info endpoint."""

    networks = fields.List(
        fields.Nested(NetworkInfo),
    )
    transfers = fields.List(
        fields.Nested(TransferInfo),
    )
    queues = fields.List(
        fields.Nested(QueueInfo),
    )


class DefaultResponseSchema(Schema):
    """Default Response Schema."""

    message = fields.Str()
    status = fields.Str()


class EventsResponseSchema(Schema):
    """Response Schema for the /events endpoint.

    Events carry the same payloads the websocket broadcasts (log entries,
    transfer and queue snapshots) plus a `seq` cursor, so their fields vary
    by `type`.
    """

    events = fields.List(
        fields.Dict(),
    )
    latest_seq = fields.Int()
    truncated = fields.Bool()
    boot = fields.Str()
