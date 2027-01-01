"""Minimal, dependency-free Protobuf codec for Feishu WebSocket pbbp2.Frame.

Matches the official ``larksuite/oapi-sdk-python`` ``pbbp2.proto`` wire layout:
- Header:
    1: key (string, wire 2)
    2: value (string, wire 2)
- Frame:
    1: SeqID (uint64, wire 0)
    2: LogID (uint64, wire 0)
    3: service (int32, wire 0)
    4: method (int32, wire 0)   # 0 = CONTROL, 1 = DATA
    5: headers (repeated Header, wire 2)
    6: payload_encoding (string, wire 2)
    7: payload_type (string, wire 2)
    8: payload (bytes, wire 2)
    9: LogIDNew (string, wire 2)
"""

from __future__ import annotations

from dataclasses import dataclass, field


FRAME_TYPE_CONTROL = 0
FRAME_TYPE_DATA = 1


@dataclass
class Header:
    key: str = ""
    value: str = ""


@dataclass
class Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: list[Header] = field(default_factory=list)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header_value(self, key: str, default: str | None = None) -> str | None:
        for item in self.headers:
            if item.key == key:
                return item.value
        return default

    def set_header(self, key: str, value: str) -> None:
        for item in self.headers:
            if item.key == key:
                item.value = value
                return
        self.headers.append(Header(key=key, value=value))


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _decode_varint(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(data)
    while offset < length:
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, offset
        shift += 7
        if shift >= 70:
            raise ValueError("Invalid protobuf varint")
    raise ValueError("Truncated protobuf varint")


def _encode_tag(field_number: int, wire_type: int) -> bytes:
    return _encode_varint((field_number << 3) | wire_type)


def _encode_bytes_field(field_number: int, raw: bytes) -> bytes:
    return _encode_tag(field_number, 2) + _encode_varint(len(raw)) + raw


def _read_slice(data: bytes, offset: int, size: int) -> tuple[bytes, int]:
    end = offset + size
    if size < 0 or end > len(data):
        raise ValueError("Truncated protobuf field")
    return data[offset:end], end


def _skip_field(data: bytes, offset: int, wire_type: int) -> int:
    if wire_type == 0:
        _, offset = _decode_varint(data, offset)
        return offset
    if wire_type == 1:
        _, offset = _read_slice(data, offset, 8)
        return offset
    if wire_type == 2:
        size, offset = _decode_varint(data, offset)
        _, offset = _read_slice(data, offset, size)
        return offset
    if wire_type == 5:
        _, offset = _read_slice(data, offset, 4)
        return offset
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def encode_header(header: Header) -> bytes:
    parts = [
        _encode_bytes_field(1, header.key.encode("utf-8")),
        _encode_bytes_field(2, header.value.encode("utf-8")),
    ]
    return b"".join(parts)


def decode_header(data: bytes) -> Header:
    header = Header()
    offset = 0
    length = len(data)
    while offset < length:
        tag, offset = _decode_varint(data, offset)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 1 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            header.key = chunk.decode("utf-8", errors="replace")
        elif field_num == 2 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            header.value = chunk.decode("utf-8", errors="replace")
        else:
            offset = _skip_field(data, offset, wire_type)
    return header


def encode_frame(frame: Frame) -> bytes:
    # Required fields 1..4 in pbbp2.proto are always serialized.
    parts = [
        _encode_tag(1, 0) + _encode_varint(frame.seq_id),
        _encode_tag(2, 0) + _encode_varint(frame.log_id),
        _encode_tag(3, 0) + _encode_varint(frame.service),
        _encode_tag(4, 0) + _encode_varint(frame.method),
    ]
    for header in frame.headers:
        parts.append(_encode_bytes_field(5, encode_header(header)))
    if frame.payload_encoding:
        parts.append(_encode_bytes_field(6, frame.payload_encoding.encode("utf-8")))
    if frame.payload_type:
        parts.append(_encode_bytes_field(7, frame.payload_type.encode("utf-8")))
    if frame.payload:
        parts.append(_encode_bytes_field(8, frame.payload))
    if frame.log_id_new:
        parts.append(_encode_bytes_field(9, frame.log_id_new.encode("utf-8")))
    return b"".join(parts)


def decode_frame(data: bytes) -> Frame:
    frame = Frame()
    offset = 0
    length = len(data)
    while offset < length:
        tag, offset = _decode_varint(data, offset)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 1 and wire_type == 0:
            frame.seq_id, offset = _decode_varint(data, offset)
        elif field_num == 2 and wire_type == 0:
            frame.log_id, offset = _decode_varint(data, offset)
        elif field_num == 3 and wire_type == 0:
            val, offset = _decode_varint(data, offset)
            frame.service = val - (1 << 64) if val >= (1 << 63) else val
        elif field_num == 4 and wire_type == 0:
            val, offset = _decode_varint(data, offset)
            frame.method = val - (1 << 64) if val >= (1 << 63) else val
        elif field_num == 5 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            frame.headers.append(decode_header(chunk))
        elif field_num == 6 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            frame.payload_encoding = chunk.decode("utf-8", errors="replace")
        elif field_num == 7 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            frame.payload_type = chunk.decode("utf-8", errors="replace")
        elif field_num == 8 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            frame.payload = bytes(chunk)
        elif field_num == 9 and wire_type == 2:
            size, offset = _decode_varint(data, offset)
            chunk, offset = _read_slice(data, offset, size)
            frame.log_id_new = chunk.decode("utf-8", errors="replace")
        else:
            offset = _skip_field(data, offset, wire_type)
    return frame
