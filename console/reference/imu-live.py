#!/usr/bin/env python3
"""HX serial framing and IMU telemetry used by the console."""

import math
import os
import select
import struct
import termios
import time


READ_TIMEOUT_SECONDS = 0.040
GYRO_RAD_PER_LSB = 0.035 * math.pi / 180.0
# Facing the robot, the HX sensor is physically +X left, +Y up, +Z forward.
# This is the same sensor-to-trunk rotation as duck-control/src/hx.rs:
# trunk = [sensor_z, sensor_x, sensor_y].
HX_MOUNT = (0.5, 0.5, 0.5, 0.5)


class FrameParser:
    """Incrementally extracts valid HX status frames from a byte stream."""

    def __init__(self):
        self.buffer = bytearray()
        self.checksum_errors = 0
        self.invalid_lengths = 0

    def feed(self, data):
        self.buffer.extend(data)

    def pop(self):
        while True:
            if len(self.buffer) < 4:
                return None
            start = self.buffer.find(b"\xff\xff")
            if start < 0:
                if self.buffer[-1:] == b"\xff":
                    self.buffer[:] = b"\xff"
                else:
                    self.buffer.clear()
                return None
            if start:
                del self.buffer[:start]
            length = self.buffer[3]
            if length < 2:
                self.invalid_lengths += 1
                del self.buffer[0]
                continue
            total = length + 4
            if len(self.buffer) < total:
                return None
            frame = bytes(self.buffer[:total])
            del self.buffer[:total]
            if sum(frame[2:]) & 0xFF != 0xFF:
                self.checksum_errors += 1
                continue
            return frame[2], frame[4], frame[5:-1]


def make_read(device_id, address, length):
    params = (address, length)
    body = (device_id, len(params) + 2, 0x02, *params)
    return bytes((0xFF, 0xFF, *body, (~sum(body)) & 0xFF))


def configure_serial(fd):
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CLOCAL | termios.CREAD
    attrs[3] = 0
    attrs[4] = termios.B1000000
    attrs[5] = termios.B1000000
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def write_all(fd, data):
    offset = 0
    deadline = time.monotonic() + READ_TIMEOUT_SECONDS
    while offset < len(data):
        remaining = max(0.0, deadline - time.monotonic())
        _, writable, _ = select.select([], [fd], [], remaining)
        if not writable:
            raise TimeoutError("serial write timed out")
        offset += os.write(fd, data[offset:])


def cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def rotate(q, vector, inverse=False):
    """Rotate a vector using q*v*q^-1, or q^-1*v*q when inverse is true."""
    q_vector = q[1:]
    twice_cross = tuple(2.0 * value for value in cross(q_vector, vector))
    correction = cross(q_vector, twice_cross)
    sign = -1.0 if inverse else 1.0
    return tuple(
        vector[i] + sign * q[0] * twice_cross[i] + correction[i]
        for i in range(3)
    )


def quaternion_multiply(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (
        aw * bw - ax * bx - ay * by - az * bz,
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
    )


def normalise(vector):
    magnitude = math.sqrt(sum(value * value for value in vector))
    if magnitude > 0.1:
        return tuple(value / magnitude for value in vector)
    return (0.0, 0.0, -1.0)


def median3(a, b, c):
    return max(a, b) if c >= max(a, b) else min(a, b) if c <= min(a, b) else c


class SharedBusDecoder:
    """Current shared-bus smallest-three decoder and host median filter."""

    def __init__(self):
        self.last_quat = (1.0, 0.0, 0.0, 0.0)
        self.quat_samples = 0
        self.gyro_history = [(0.0, 0.0, 0.0), (0.0, 0.0, 0.0)]
        self.gravity_history = [(0.0, 0.0, -1.0), (0.0, 0.0, -1.0)]

    @property
    def ready(self):
        return self.quat_samples >= 25

    def decode(self, payload):
        sensor_gyro = tuple(
            value * GYRO_RAD_PER_LSB for value in struct.unpack("<hhh", payload[:6])
        )
        gyro = rotate(HX_MOUNT, sensor_gyro)

        bits = int.from_bytes(payload[6:], "little")
        if bits & (1 << 47):
            raise ValueError("MCU IMU未就绪或四元数无效")
        omitted = (bits >> 45) & 3
        quaternion = [0.0] * 4
        slot = 0
        for axis in range(4):
            if axis == omitted:
                continue
            value = (bits >> (15 * slot)) & 0x7fff
            value = value - 0x8000 if value & 0x4000 else value
            if value == -16384:
                raise ValueError("四元数压缩分量无效")
            quaternion[axis] = value / (16383 * math.sqrt(2))
            slot += 1
        remainder = 1 - sum(value * value for value in quaternion)
        if remainder < .25 - .0001:
            raise ValueError("四元数省略分量无效")
        quaternion[omitted] = math.sqrt(remainder)
        if max(map(abs, quaternion)) > quaternion[omitted] + .0001:
            raise ValueError("四元数没有省略最大分量")
        inverse = (HX_MOUNT[0], -HX_MOUNT[1], -HX_MOUNT[2], -HX_MOUNT[3])
        quaternion = quaternion_multiply(quaternion, inverse)
        magnitude = math.sqrt(sum(value * value for value in quaternion))
        self.last_quat = tuple(value / magnitude for value in quaternion)
        self.quat_samples = min(self.quat_samples + 1, 0xffffffff)

        gravity = normalise(rotate(self.last_quat, (0.0, 0.0, -1.0), inverse=True))
        filtered_gyro = tuple(
            median3(self.gyro_history[0][i], self.gyro_history[1][i], gyro[i])
            for i in range(3)
        )
        filtered_gravity = tuple(
            median3(
                self.gravity_history[0][i],
                self.gravity_history[1][i],
                gravity[i],
            )
            for i in range(3)
        )
        self.gyro_history = [self.gyro_history[1], gyro]
        self.gravity_history = [self.gravity_history[1], gravity]
        return filtered_gyro, filtered_gravity, self.last_quat, sensor_gyro






def signed_magnitude(raw, sign_bit):
    magnitude = raw & ((1 << sign_bit) - 1)
    return -magnitude if raw & (1 << sign_bit) else magnitude
