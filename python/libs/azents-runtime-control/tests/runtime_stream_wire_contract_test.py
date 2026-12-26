"""Wire contract checks for the current Runtime Stream Session protocol."""

from google.protobuf import descriptor_pb2

from azents_runtime_control.proto import (
    runtime_runner_control_pb2,
    runtime_stream_session_pb2,
)


def test_runner_control_session_offer_wire_contract() -> None:
    """Keep the current offer in Runner Control and protect reserved wire slots."""
    control = runtime_runner_control_pb2.RunnerControlMessage.DESCRIPTOR
    assert "stream_session_offer" in {
        field.name for field in control.oneofs_by_name["payload"].fields
    }

    offer = runtime_runner_control_pb2.RunnerSessionOffer.DESCRIPTOR
    assert {field.name for field in offer.fields} == {
        "runtime_id",
        "desired_generation",
        "runner_generation",
        "owner_boot_id",
        "session_lease_id",
        "lease_generation",
        "join_nonce",
        "protocol_fingerprint",
        "registration_deadline_at",
    }

    descriptor = descriptor_pb2.FileDescriptorProto.FromString(
        runtime_runner_control_pb2.DESCRIPTOR.serialized_pb
    )
    messages = {message.name: message for message in descriptor.message_type}
    control_message = messages[control.name]
    assert {(value.start, value.end) for value in control_message.reserved_range} == {
        (27, 28),
        (28, 29),
    }
    assert set(control_message.reserved_name) == {
        "web_open_intent",
        "web_cancel_intent",
    }

    offer_message = messages[offer.name]
    assert {(value.start, value.end) for value in offer_message.reserved_range} == {
        (4, 5),
        (8, 9),
        (9, 10),
    }
    assert set(offer_message.reserved_name) == {
        "owner_replica_id",
        "connect_address",
        "tls_server_name",
    }


def test_open_acceptance_uses_the_bounded_route_path_enum() -> None:
    """Expose only local or one-hop relay path classification."""
    descriptor = runtime_stream_session_pb2.RuntimeStreamSessionOpenAccepted.DESCRIPTOR
    field = descriptor.fields_by_name["route_path"]
    assert field.number == 4
    assert field.enum_type is not None
    assert {value.name: value.number for value in field.enum_type.values} == {
        "RUNTIME_STREAM_SESSION_ROUTE_PATH_UNSPECIFIED": 0,
        "RUNTIME_STREAM_SESSION_ROUTE_PATH_LOCAL": 1,
        "RUNTIME_STREAM_SESSION_ROUTE_PATH_RELAY": 2,
    }
